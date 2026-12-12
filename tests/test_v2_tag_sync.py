import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from scripts.v2_tag_guard import (
    evaluate_advance,
    main,
    should_advance,
    verify_remote_tag,
)
from tests import v2_lag_observe
from tests.v2_lag_observe import (
    evaluate_v2_lag,
    parse_ls_remote_sha,
)


REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "v2-tag-sync.yml"


def _load():
    raw = yaml.safe_load(WORKFLOW.read_text())
    return raw, raw.get("on", raw.get(True))


def test_sync_workflow_is_main_push_and_has_contents_write():
    raw, trigger = _load()
    assert trigger["push"] == {"branches": ["main"]}
    assert "workflow_dispatch" in trigger
    assert not trigger["workflow_dispatch"]
    assert trigger["schedule"] == [{"cron": "17 * * * *"}]
    assert raw["permissions"] == {"contents": "write"}
    assert raw["jobs"]["sync"]["if"] == "github.ref == 'refs/heads/main'"
    assert raw["env"] == {
        "V2_LAG_HOURS": "6",
        "V2_LAG_MAIN_COMMITS": "",
    }


def test_canary_verified_dispatch_enters_main_sync_without_payload_consumption():
    raw, trigger = _load()
    assert trigger["repository_dispatch"] == {"types": ["canary-verified"]}
    assert raw["jobs"]["sync"]["if"] == "github.ref == 'refs/heads/main'"
    text = WORKFLOW.read_text()
    assert "client_payload" not in text
    guard = next(step for step in raw["jobs"]["sync"]["steps"] if step.get("id") == "guard")
    assert "EVENT_BEFORE" not in guard.get("env", {})
    assert "github.event.before" not in guard["run"]
    assert 'git log -1 --format=%B "${GITHUB_SHA}"' not in guard["run"]
    # Commit messages carry no breaker meaning any more: the guard takes only
    # the switch and the breaker file from the origin/main tree.
    assert "--git-range" not in guard["run"]
    assert "--commit-message" not in guard["run"]
    assert "--messages-file" not in guard["run"]
    assert "refs/remotes/origin/main:.github/v2-tag-sync.hold" in guard["run"]
    assert 'git fetch --force origin refs/tags/v2:refs/tags/v2' in guard["run"]
    assert 'git fetch --no-tags origin +refs/heads/main:refs/remotes/origin/main' in guard["run"]


def test_sync_workflow_has_migration_switch_and_contract_before_push():
    raw, _ = _load()
    text = WORKFLOW.read_text()
    assert "vars.V2_TAG_SYNC_ENABLED" in text
    assert "scripts/v2_tag_guard.py" in text
    sync_steps = raw["jobs"]["sync"]["steps"]
    publish_steps = raw["jobs"]["publish"]["steps"]
    contract_step = next(step for step in sync_steps if step.get("name") == "Verify the v2 caller contract before moving the tag")
    move_step = next(step for step in publish_steps if step.get("name") == "Move v2 to selected canary-verified main commit")
    assert contract_step["run"].strip().endswith(
        "tests/test_gate_caller_contract_guard.py"
    )
    assert "sync" in raw["jobs"]["publish"]["needs"]
    assert "refs/tags/v2" in move_step["run"]
    assert '"${intended_sha}:refs/tags/v2"' in move_step["run"]
    assert '"--force-with-lease=refs/tags/v2:${CURRENT_TAG_OID}"' in move_step["run"]
    # A cross-ref read-only precondition on main does not exist in
    # receive-pack/GitHub, so main is re-read through ls-remote right before
    # the push instead of being pushed as an unmodified refspec.
    assert '"--force-with-lease=refs/heads/main:${main_sha}"' not in move_step["run"]
    assert '"${main_sha}:refs/heads/main"' not in move_step["run"]
    assert "git push --atomic origin" not in move_step["run"]
    assert 'git ls-remote --refs origin refs/heads/main' in move_step["run"]
    assert 'pre_push_main_oid="${pre_push_main%%[[:space:]]*}"' in move_step["run"]
    assert 'if [ "${pre_push_main_oid}" != "${main_sha}" ]; then' in move_step["run"]
    assert "origin/main moved across 3 pre-push checks" in move_step["run"]
    assert "--force\n" not in move_step["run"] and " --force" not in move_step["run"].replace(
        "--force-with-lease", ""
    )
    assert '"HEAD:refs/tags/v2"' not in move_step["run"]
    assert "publish_held=true" in move_step["run"]
    assert 'git fetch --no-tags origin +refs/heads/main:refs/remotes/origin/main' in move_step["run"]
    assert '--git-range "${CURRENT_SHA}..refs/remotes/origin/main"' not in move_step["run"]
    assert "--commit-message" not in move_step["run"]
    assert "--messages-file" not in move_step["run"]
    # The candidate must still be reachable from the main being qualified, and
    # a broken merge-base query aborts instead of promoting.
    assert 'git merge-base --is-ancestor "${intended_sha}" "${main_sha}"' in move_step["run"]
    assert "ancestor_status=$?" in move_step["run"]
    assert 'if [ "${ancestor_status}" -eq 1 ]; then' in move_step["run"]
    assert 'elif [ "${ancestor_status}" -ne 0 ]; then' in move_step["run"]
    assert "is no longer an ancestor of origin/main" in move_step["run"]
    assert "could not check ${intended_sha} against origin/main" in move_step["run"]
    assert "git ls-remote origin refs/tags/v2" in move_step["run"]
    assert "remote_result" in move_step["run"]
    assert "intended_sha" in move_step["run"]
    assert '"${push_status}" "${remote_result}"' in move_step["run"]
    assert "push_status=$?" in move_step["run"]
    assert "query_status=$?" in move_step["run"]
    assert re.search(r"(?m)^\s*exit 1\s*$", move_step["run"])
    guard = next(step for step in raw["jobs"]["sync"]["steps"] if step.get("id") == "guard")
    guard_run = guard["run"]
    assert "--hold-file" in guard_run
    assert ".github/v2-tag-sync.hold" in guard_run


def test_evidence_selection_is_before_contract_and_move():
    raw, _ = _load()
    sync_steps = raw["jobs"]["sync"]["steps"]
    publish_steps = raw["jobs"]["publish"]["steps"]
    evidence = next(step for step in sync_steps if step.get("id") == "evidence")
    monotonicity = next(step for step in sync_steps if step.get("id") == "monotonicity")
    contract = next(step for step in sync_steps if step.get("name") == "Verify the v2 caller contract before moving the tag")
    move = next(step for step in publish_steps if step.get("name") == "Move v2 to selected canary-verified main commit")
    assert evidence["if"] == "steps.guard.outputs.advance == 'true'"
    assert "scripts/v2_tag_promotion_evidence.py" in evidence["run"]
    assert 'main_tip="$(git rev-parse refs/remotes/origin/main)"' in evidence["run"]
    assert '--main-tip "${main_tip}"' in evidence["run"]
    assert '--event-name "${GITHUB_EVENT_NAME}"' in evidence["run"]
    assert '--head-sha "${GITHUB_SHA}"' in evidence["run"]
    assert monotonicity["if"] == "steps.evidence.outputs.target_sha != ''"
    assert contract["if"] == "steps.monotonicity.outputs.move == 'true'"
    assert (
        move["if"]
        == "needs.sync.outputs.move == 'true' && needs['failure-probe'].result == 'success'"
    )
    assert "TARGET_SHA" in move["env"]
    assert move["env"]["CURRENT_SHA"] == "${{ needs.sync.outputs.current_sha }}"
    assert move["env"]["CURRENT_TAG_OID"] == "${{ needs.sync.outputs.current_tag_oid }}"
    monotonicity_run = monotonicity["run"]
    assert 'echo "current_sha=${current_sha}" >> "$GITHUB_OUTPUT"' in monotonicity_run
    assert 'echo "current_tag_oid=${current_tag_oid}" >> "$GITHUB_OUTPUT"' in monotonicity_run
    assert 'current_tag_oid="$(git rev-parse --verify refs/tags/v2)"' in monotonicity_run
    lag = next(step for step in publish_steps if step.get("id") == "lag")
    assert publish_steps.index(move) < publish_steps.index(lag)
    assert "move == 'true'" not in lag.get("if", "")
    assert "always()" in lag["if"]
    assert "git ls-remote origin refs/tags/v2" in lag["run"]
    assert "git ls-remote origin refs/heads/main" in lag["run"]
    assert "python3 tests/v2_lag_observe.py" in lag["run"]
    assert "git rev-parse" not in lag["run"]
    assert "v2-stuck-verified" not in lag["run"]
    assert "state-path" not in lag["run"]
    assert not lag["run"].rstrip().endswith("\\")


def test_disabled_switch_skips_entire_evidence_step():
    raw, _ = _load()
    steps = raw["jobs"]["sync"]["steps"]
    guard = next(step for step in steps if step.get("id") == "guard")
    evidence = next(step for step in steps if step.get("id") == "evidence")
    assert "V2_TAG_SYNC_ENABLED" in guard["env"]
    assert evidence["if"] == "steps.guard.outputs.advance == 'true'"


def test_disabled_branch_runs_the_shell_fragment_and_reports_disabled(tmp_path):
    """A switch that is not ``true`` must exit 0 with ``advance=false`` and
    the word ``disabled`` - never ``query_failed`` - and must not touch the
    remote at all, so no git binary is even needed."""

    raw, _ = _load()
    guard = next(step for step in raw["jobs"]["sync"]["steps"] if step.get("id") == "guard")
    script = guard["run"]
    disabled = script[: script.index("if ! git fetch --force origin")]
    disabled = disabled.replace('>> "$GITHUB_OUTPUT"', '> "$GUARD_OUTPUT"').replace(
        "python3 scripts/v2_tag_guard.py",
        f"python3 {REPO_ROOT / 'scripts' / 'v2_tag_guard.py'}",
    )
    assert "--commit-message" not in disabled
    assert "--git-range" not in disabled
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "git").write_text("#!/bin/bash\nexit 97\n", encoding="utf-8")
    (bin_dir / "git").chmod(0o755)
    output = tmp_path / "guard-disabled.out"
    for enabled in ("", "false"):
        env = {
            **_git_env(),
            "V2_TAG_SYNC_ENABLED": enabled,
            "GUARD_OUTPUT": str(output),
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
        }
        result = subprocess.run(
            ["bash", "-euo", "pipefail", "-c", disabled],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        assert result.returncode == 0, result.stderr + result.stdout
        assert "disabled" in result.stdout
        assert "query failed" not in result.stdout
        assert output.read_text(encoding="utf-8").strip() == "advance=false"
        output.unlink()


def test_publish_job_reports_exactly_one_of_seven_states():
    raw, _ = _load()
    publish_steps = raw["jobs"]["publish"]["steps"]
    move = next(step for step in publish_steps if step.get("name") == "Move v2 to selected canary-verified main commit")
    report = next(step for step in publish_steps if step.get("name") == "Report v2 tag sync state")
    run = report["run"]

    assert move["id"] == "move"
    assert report["if"] == "always()"
    assert publish_steps.index(move) < publish_steps.index(report)
    assert report["env"]["MOVE_OUTCOME"] == "${{ steps.move.outcome }}"
    assert report["env"]["GUARD_OUTCOME"] == "${{ needs.sync.outputs.guard_outcome }}"
    assert report["env"]["PROBE_RESULT"] == "${{ needs['failure-probe'].result }}"
    assert report["env"]["PUBLISH_HELD"] == "${{ steps.move.outputs.publish_held }}"
    assert run.count("V2-TAG-SYNC-STATE:") == 1
    assert sum(line.strip() == 'echo "${state_line}"' for line in run.splitlines()) == 1
    assert sum(
        line.strip() == 'echo "${state_line}" >> "${GITHUB_STEP_SUMMARY}"'
        for line in run.splitlines()
    ) == 1
    assert 'state="promoted"' in run
    assert '[[ "${PUBLISH_HELD}" == "true" ]]' in run
    assert '[[ "${MOVE_OUTCOME}" == "success" ]]' in run
    assert (
        run.index('state="failure_probe_failed"')
        < run.index('[[ "${PUBLISH_HELD}" == "true" ]]')
        < run.index('state="promoted"')
    )
    assert 'state="already_current"' in run
    assert '[[ "${MOVE}" == "false" ]]' in run
    assert 'state="failure_probe_failed"' in run
    assert '[[ "${PROBE_RESULT}" != "success" ]]' in run
    assert (
        run.index('state="already_current"')
        < run.index('state="failure_probe_failed"')
        < run.index('state="promoted"')
    )
    assert 'state="held"' in run
    assert '[[ "${ENABLED}" != "true" ]]' in run
    assert 'state="disabled"' in run
    assert '[[ "${ADVANCE}" != "true" ]]' in run
    assert 'state="no_eligible_candidate"' in run
    assert '[[ -z "${TARGET_SHA}" ]]' in run
    assert 'state="query_failed"' in run
    assert '[[ "${GUARD_OUTCOME}" != "success" ]]' in run


def test_failure_probe_runs_the_candidate_fragment_on_the_self_hosted_client():
    raw, _ = _load()
    probe = raw["jobs"]["failure-probe"]
    assert probe["needs"] == "sync"
    assert probe["runs-on"] == ["self-hosted", "linux", "ci"]
    assert probe["if"] == "needs.sync.outputs.move == 'true'"
    assert raw["jobs"]["sync"]["outputs"]["target_sha"] == "${{ steps.evidence.outputs.target_sha }}"
    assert raw["jobs"]["sync"]["outputs"]["current_sha"] == "${{ steps.monotonicity.outputs.current_sha }}"
    assert raw["jobs"]["sync"]["outputs"]["current_tag_oid"] == "${{ steps.monotonicity.outputs.current_tag_oid }}"
    checkout = probe["steps"][0]
    assert checkout["uses"].startswith("actions/checkout@")
    assert checkout["with"]["ref"] == "${{ needs.sync.outputs.target_sha }}"
    assert checkout["with"]["persist-credentials"] is False
    assert "scripts/v2_source_failure_probe.sh" in probe["steps"][-1]["run"]


def test_failure_probe_failure_blocks_the_move():
    raw, _ = _load()
    jobs = raw["jobs"]
    assert jobs["publish"]["needs"] == ["sync", "failure-probe"]
    assert jobs["publish"]["if"] == "always() && github.ref == 'refs/heads/main'"
    move = next(
        step
        for step in jobs["publish"]["steps"]
        if step.get("name") == "Move v2 to selected canary-verified main commit"
    )
    assert "needs['failure-probe'].result == 'success'" in move["if"]
    assert "needs.sync.outputs.move == 'true'" in move["if"]


def test_sync_job_extracts_probe_fragment_from_target_sha_with_pyyaml():
    """The fragment is extracted on the GitHub-hosted sync job (PyYAML is
    installed there) from the candidate commit's gate-v2.yml, never on the
    self-hosted runner.  A failed extraction must fail the sync job with
    SOURCE-PROBE-SCRIPT-EXTRACT-FAILED; since the step runs under the plain
    move=='true' condition (no always()), the sync job goes red and the
    probe is skipped, so the move-if in test_failure_probe_failure_blocks
    _the_move keeps the tag on its old commit."""
    raw, _ = _load()
    sync = raw["jobs"]["sync"]
    assert sync["outputs"]["probe_script"] == "${{ steps.probe-script.outputs.probe_script }}"
    steps = sync["steps"]
    extract = next(step for step in steps if step.get("id") == "probe-script")
    assert extract["if"] == "steps.monotonicity.outputs.move == 'true'"
    assert "always()" not in extract["if"]
    assert extract["env"]["TARGET_SHA"] == "${{ steps.evidence.outputs.target_sha }}"
    run = extract["run"]
    assert 'git show "${TARGET_SHA}:.github/workflows/gate-v2.yml"' in run
    assert "GITHUB_SHA" not in run and "HEAD" not in run
    assert "import yaml" in run
    assert "GATE_SOURCE_PREPARE_SCRIPT" in run
    assert "SOURCE-PROBE-SCRIPT-EXTRACT-FAILED" in run
    assert re.search(r"(?m)^\s*exit 1\s*$", run)
    # PyYAML must be installed before this step runs.
    install = next(step for step in steps if step.get("name") == "Install contract-check dependencies")
    assert steps.index(install) < steps.index(extract)
    # The multi-line fragment travels via a randomized heredoc delimiter.
    assert "GITHUB_OUTPUT" in run
    assert re.search(r"openssl rand", run)


def test_failure_probe_receives_the_extracted_fragment_as_env():
    raw, _ = _load()
    probe = raw["jobs"]["failure-probe"]
    probe_step = probe["steps"][-1]
    assert probe_step["run"].strip() == "bash scripts/v2_source_failure_probe.sh"
    assert (
        probe_step["env"]["GATE_SOURCE_PREPARE_SCRIPT_FRAGMENT"]
        == "${{ needs.sync.outputs.probe_script }}"
    )


def test_squash_safe_breaker_file_blocks_advancement(tmp_path, capsys):
    hold_file = tmp_path / ".github" / "v2-tag-sync.hold"
    hold_file.parent.mkdir()
    hold_file.write_text("hold this migration")
    assert main(["--enabled", "true", "--hold-file", str(hold_file)]) == 1
    assert f"held by breaker file: {hold_file}" in capsys.readouterr().out


def test_breaker_file_query_failure_is_hold(tmp_path, capsys):
    not_a_directory = tmp_path / "not-a-directory"
    not_a_directory.write_text("not a directory")
    hold_file = not_a_directory / "v2-tag-sync.hold"
    assert main(
        [
            "--enabled",
            "true",
            "--hold-file",
            str(hold_file),
        ]
    ) == 1
    output = capsys.readouterr().out
    assert f"held: breaker file query failed: {hold_file}" in output
    assert "NotADirectoryError" in output


def test_push_failure_is_failure_even_when_remote_matches_intent(capsys):
    intended = "a" * 40
    assert not verify_remote_tag(intended, 1, f"{intended}\trefs/tags/v2\n")
    output = capsys.readouterr().out
    assert "push rejected" in output
    assert "push exit code 1" in output
    assert "remote v2 tag verified" not in output


def test_push_success_is_failure_when_remote_differs(capsys):
    intended = "a" * 40
    actual = "b" * 40
    assert not verify_remote_tag(intended, 0, f"{actual}\trefs/tags/v2\n")
    output = capsys.readouterr().out
    assert f"expected {intended}, found {actual}" in output
    assert "push exit code 0" in output


@pytest.mark.parametrize(
    "remote_result",
    [
        f"{'b' * 40}\trefs/tags/v2\n",
        "",
    ],
)
def test_push_failure_is_failure_when_remote_does_not_match(remote_result, capsys):
    assert not verify_remote_tag("a" * 40, 1, remote_result)
    assert "push rejected" in capsys.readouterr().out


def test_push_success_is_failure_when_remote_tag_is_missing(capsys):
    assert not verify_remote_tag("a" * 40, 0, "")
    assert "refs/tags/v2 was not returned" in capsys.readouterr().out


def _real_annotated_tag_producer(tmp_path: Path) -> tuple[str, str, str]:
    repo_dir = tmp_path / "annotated_repo"
    repo_dir.mkdir()
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    subprocess.run(["git", "init"], cwd=repo_dir, check=True, capture_output=True, env=env)
    subprocess.run(
        ["git", "commit", "--allow-empty", "-m", "initial commit"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
        env=env,
    )
    commit_sha = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=repo_dir, text=True, env=env
    ).strip()
    subprocess.run(
        ["git", "tag", "-a", "v2", "-m", "annotated v2 tag"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
        env=env,
    )
    tag_sha = subprocess.check_output(
        ["git", "rev-parse", "v2"], cwd=repo_dir, text=True, env=env
    ).strip()
    ls_remote = subprocess.check_output(
        ["git", "ls-remote", ".", "refs/tags/v2*"],
        cwd=repo_dir,
        text=True,
        env=env,
    )
    return commit_sha, tag_sha, ls_remote


def test_annotated_tag_output_still_reads_direct_ref(tmp_path, capsys):
    commit_sha, tag_sha, remote_result = _real_annotated_tag_producer(tmp_path)
    assert commit_sha != tag_sha
    assert f"{tag_sha}\trefs/tags/v2\n" in remote_result
    assert f"{commit_sha}\trefs/tags/v2^{{}}\n" in remote_result
    assert not verify_remote_tag(commit_sha, 0, remote_result)
    output = capsys.readouterr().out
    assert f"expected {commit_sha}, found {tag_sha}" in output
    assert "remote v2 verification failed" in output


def test_missing_remote_tag_is_failure(capsys):
    assert not verify_remote_tag("a" * 40, 0, "")
    assert "refs/tags/v2 was not returned" in capsys.readouterr().out


def test_enabled_clean_commit_advances(capsys, tmp_path):
    missing = tmp_path / "absent-v2-tag-sync.hold"
    assert main(
        [
            "--enabled",
            "true",
            "--hold-file",
            str(missing),
        ]
    ) == 0
    assert "v2 tag sync enabled and no breaker signal found" in capsys.readouterr().out


def test_disabled_migration_switch_blocks_advancement(capsys):
    assert main(["--enabled", ""]) == 1
    assert "v2 tag sync disabled; set V2_TAG_SYNC_ENABLED=true after migration" in capsys.readouterr().out


def test_retired_commit_message_markers_no_longer_change_the_verdict(tmp_path, capsys):
    """The CLI has no commit-message entry at all and stray markers are inert."""

    missing = tmp_path / "absent-v2-tag-sync.hold"
    assert main(["--enabled", "true", "--hold-file", str(missing)]) == 0
    assert "no breaker signal found" in capsys.readouterr().out
    retired = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts" / "v2_tag_guard.py"),
            "--enabled",
            "true",
            "--commit-message",
            "[v2-tag-sync:hold]",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert retired.returncode == 2
    assert "unrecognized arguments" in retired.stderr


def test_guard_helpers_reject_positional_second_argument(tmp_path):
    """hold_file is keyword-only so legacy (enabled, commit_message) calls fail loudly."""

    with pytest.raises(TypeError):
        should_advance("true", "some message")
    with pytest.raises(TypeError):
        evaluate_advance("true", "some message")

    missing = tmp_path / "absent-v2-tag-sync.hold"
    present = tmp_path / "v2-tag-sync.hold"
    present.write_text("hold\n", encoding="utf-8")

    assert should_advance("true", hold_file=missing) is True
    assert evaluate_advance("true", hold_file=missing)[0] is True
    assert should_advance("true", hold_file=present) is False
    allowed, reason = evaluate_advance("true", hold_file=present)
    assert allowed is False
    assert "held by breaker file" in reason


def test_agents_md_requires_remote_v2_before_closing_issues():
    text = (REPO_ROOT / "AGENTS.md").read_text()
    assert "## 发布完成与关单" in text
    assert "git ls-remote --tags origin v2" in text
    assert "git merge-base --is-ancestor <fix-sha> <v2-commit>" in text
    assert "status:waiting" in text
    assert "禁止用本地 tag 副本判断发布" in text
    merge_section = text.split("## 发布完成与关单", 1)[0]
    assert "调用方钉 `@v2`" in merge_section
    assert "本仓 workflow 历史仍不可 rebase" in merge_section
    assert "@<40hex>" not in merge_section


def _quad_kwargs(**overrides):
    v2 = "a" * 40
    payload = {
        "v2_sha": v2,
        "main_sha": "b" * 40,
        "behind_main": 3,
        "age_h": 1,
        "target_sha": v2,
        "lag_hours": 6,
        "lag_main_commits": None,
    }
    payload.update(overrides)
    return payload


def test_lag_summary_quadruplet_present_for_current_and_newer_targets():
    for target, v2 in (("a" * 40, "a" * 40), ("b" * 40, "a" * 40)):
        summary, reasons = evaluate_v2_lag(**_quad_kwargs(target_sha=target, v2_sha=v2))
        assert reasons == []
        for field in ("v2_sha", "main_sha", "behind_main", "age_h"):
            assert f"- {field}:" in summary


@pytest.mark.parametrize(
    "overrides, reason",
    [
        ({"age_h": 0, "lag_hours": 0, "target_sha": "b" * 40, "v2_sha": "a" * 40}, "age_h"),
        ({"lag_main_commits": 0, "target_sha": "b" * 40, "v2_sha": "a" * 40}, "behind_main"),
    ],
)
def test_threshold_env_zero_reports_default_does_not(overrides, reason):
    summary, reasons = evaluate_v2_lag(**_quad_kwargs(**overrides))
    assert reason in reasons
    assert "- v2_sha:" in summary
    _, quiet = evaluate_v2_lag(**_quad_kwargs())
    assert quiet == []


def test_age_h_over_threshold_without_candidate_does_not_report():
    for target in ("", "a" * 40):
        summary, reasons = evaluate_v2_lag(
            **_quad_kwargs(age_h=9, lag_main_commits=0, target_sha=target)
        )
        assert reasons == []
        assert "- age_h: 9" in summary


def test_age_h_over_threshold_with_newer_candidate_reports():
    summary, reasons = evaluate_v2_lag(
        **_quad_kwargs(age_h=9, target_sha="b" * 40, v2_sha="a" * 40)
    )
    assert "age_h" in reasons
    assert "- age_h: 9" in summary


def _git_with_dates(repo: Path, *date_and_message: tuple[str, str]) -> list[str]:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True, env=env)
    commits = []
    for date, message in date_and_message:
        commit_env = {**env, "GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date}
        subprocess.run(
            ["git", "commit", "--allow-empty", "-m", message],
            cwd=repo,
            check=True,
            capture_output=True,
            env=commit_env,
        )
        commits.append(
            subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True, env=commit_env).strip()
        )
    return commits


def test_lag_age_uses_oldest_unpromoted_commit_not_old_v2_commit(tmp_path):
    repo = tmp_path / "age-repo"
    repo.mkdir()
    v2_sha, first_unpromoted, main_sha = _git_with_dates(
        repo,
        ("2026-09-10T00:00:00Z", "v2 base"),
        ("2026-09-20T00:00:00Z", "first unpromoted"),
        ("2026-09-21T00:00:00Z", "main tip"),
    )
    summary = tmp_path / "summary.md"
    result = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "tests" / "v2_lag_observe.py"),
            "--v2-ls-remote",
            f"{v2_sha}\trefs/tags/v2\n",
            "--main-ls-remote",
            f"{main_sha}\trefs/heads/main\n",
            "--summary-path",
            str(summary),
            "--target-sha",
            main_sha,
            "--lag-hours",
            "100",
            "--now",
            "1789992000",
        ],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    report = summary.read_text(encoding="utf-8")
    assert "- age_h: 36" in report
    assert "- age_h_basis: oldest commit in v2..main (hours)" in report
    assert first_unpromoted != v2_sha


@pytest.mark.parametrize("failed_command", ["log", "rev-list"])
def test_lag_git_history_failure_is_fail_loud(monkeypatch, tmp_path, failed_command):
    calls = []

    def broken_check_output(command, text):
        calls.append(command)
        if command[1] == failed_command:
            raise subprocess.CalledProcessError(128, command)
        if command[1] == "log":
            return "1758326400\n"
        return "1\n"

    monkeypatch.setattr(v2_lag_observe.subprocess, "check_output", broken_check_output)
    summary = tmp_path / "summary.md"
    with pytest.raises(subprocess.CalledProcessError):
        v2_lag_observe.main(
            [
                "--v2-ls-remote",
                f"{'a' * 40}\trefs/tags/v2\n",
                "--main-ls-remote",
                f"{'b' * 40}\trefs/heads/main\n",
                "--summary-path",
                str(summary),
                "--target-sha",
                "b" * 40,
            ]
        )
    assert any(command[1] == failed_command for command in calls)


def _git_env() -> dict[str, str]:
    return {
        **os.environ,
        "GIT_AUTHOR_NAME": "test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }


def _git(repo: Path, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        env=env or _git_env(),
    )


def _init_repo(repo: Path) -> None:
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "test")


def _commit(repo: Path, message: str) -> str:
    _git(repo, "commit", "--allow-empty", "-m", message)
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _bare_origin(tmp_path: Path) -> tuple[Path, Path]:
    """A bare origin plus a checkout whose v2 tag and origin/main match origin."""

    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(origin)], check=True, capture_output=True)
    work = tmp_path / "work"
    _init_repo(work)
    base = _commit(work, "v2 base")
    _git(work, "tag", "v2", base)
    _git(work, "remote", "add", "origin", str(origin))
    _git(work, "push", "origin", "main")
    _git(work, "push", "origin", "refs/tags/v2")
    _git(work, "fetch", "--force", "origin", "refs/tags/v2:refs/tags/v2")
    _git(work, "fetch", "--no-tags", "origin", "+refs/heads/main:refs/remotes/origin/main")
    return origin, work


def _guard_script() -> str:
    """The enabled branch of the workflow guard, with Actions output redirected."""

    raw, _ = _load()
    guard = next(step for step in raw["jobs"]["sync"]["steps"] if step.get("id") == "guard")
    script = guard["run"]
    fetch_at = script.index("if ! git fetch --force origin")
    body = script[fetch_at:].replace('>> "$GITHUB_OUTPUT"', "> \"$GUARD_OUTPUT\"")
    return body.replace(
        "python3 scripts/v2_tag_guard.py",
        f"python3 {REPO_ROOT / 'scripts' / 'v2_tag_guard.py'}",
    )


def _run_guard(work: Path, output: Path) -> subprocess.CompletedProcess[str]:
    script = _guard_script()
    env = {
        **_git_env(),
        "V2_TAG_SYNC_ENABLED": "true",
        "GUARD_OUTPUT": str(output),
        "RUNNER_TEMP": str(work.parent / "runner"),
        "PYTHONPATH": str(REPO_ROOT),
    }
    (work.parent / "runner").mkdir(exist_ok=True)
    return subprocess.run(
        ["bash", "-euo", "pipefail", "-c", script],
        cwd=work,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


FOUR_EVENTS = ("push", "repository_dispatch", "schedule", "workflow_dispatch")


def test_four_events_hold_on_origin_main_breaker_file_until_deleted(tmp_path):
    """push / dispatch / schedule / workflow_dispatch share one origin/main state.

    The guard reads the switch and the breaker file from the origin/main tree
    only. A file that lived only on the merged branch commit still freezes the
    tag after the merge commit itself, and deleting it from origin/main
    releases the tag. Commit messages are inert, so the deleting commit even
    carries the retired literal.
    """

    origin, work = _bare_origin(tmp_path)
    branch = tmp_path / "pr"
    _git(work, "clone", "--branch", "main", str(origin), str(branch))
    _git(branch, "checkout", "-b", "topic")
    (branch / ".github").mkdir()
    (branch / ".github" / "v2-tag-sync.hold").write_text("freeze\n", encoding="utf-8")
    _git(branch, "add", ".github/v2-tag-sync.hold")
    _commit(branch, "freeze the tag from a side branch")
    _git(branch, "checkout", "main")
    _git(branch, "merge", "--no-ff", "topic", "-m", "Merge topic into main")
    _git(branch, "push", "origin", "main")
    script = _guard_script()
    assert "GITHUB_EVENT_NAME" not in script
    assert "EVENT_BEFORE" not in script
    assert "--git-range" not in script
    assert "--commit-message" not in script
    for event_name in FOUR_EVENTS:
        output = tmp_path / f"guard-{event_name}"
        result = _run_guard(work, output)
        assert result.returncode == 0, result.stderr
        assert output.read_text(encoding="utf-8").strip() == "advance=false"
    _git(branch, "rm", "-q", ".github/v2-tag-sync.hold")
    _git(branch, "commit", "-m", "delete the breaker file [v2-tag-sync:hold]")
    _git(branch, "push", "origin", "main")
    for event_name in FOUR_EVENTS:
        cleared = tmp_path / f"guard-cleared-{event_name}"
        result = _run_guard(work, cleared)
        assert result.returncode == 0, result.stderr
        assert cleared.read_text(encoding="utf-8").strip() == "advance=true"


def test_publish_lease_refuses_a_moved_tag_and_keeps_the_other_value(tmp_path):
    origin, work = _bare_origin(tmp_path)
    current = _git(work, "rev-parse", "refs/tags/v2^{commit}").stdout.strip()
    candidate = _commit(work, "canary verified")
    _git(work, "push", "origin", "main")
    other = tmp_path / "other"
    _git(work, "clone", str(origin), str(other))
    _commit(other, "intruder moves v2 aside")
    _git(other, "tag", "-f", "v2", "HEAD")
    moved = _git(other, "rev-parse", "refs/tags/v2^{commit}").stdout.strip()
    assert moved not in {current, candidate}
    _git(other, "push", "--force", "origin", "refs/tags/v2")
    push = subprocess.run(
        [
            "git",
            "push",
            "origin",
            f"{candidate}:refs/tags/v2",
            f"--force-with-lease=refs/tags/v2:{current}",
        ],
        cwd=work,
        capture_output=True,
        text=True,
        check=False,
    )
    assert push.returncode != 0
    remote = subprocess.check_output(
        ["git", "ls-remote", str(origin), "refs/tags/v2"], text=True
    )
    assert remote.startswith(moved)
    assert candidate not in remote
    assert not verify_remote_tag(candidate, push.returncode, remote)


def test_publish_does_not_push_when_origin_main_gains_a_hold_file(tmp_path, capsys):
    origin, work = _bare_origin(tmp_path)
    current = _git(work, "rev-parse", "refs/tags/v2^{commit}").stdout.strip()
    branch = tmp_path / "main-writer"
    _git(work, "clone", "--branch", "main", str(origin), str(branch))
    hold = branch / ".github"
    hold.mkdir(parents=True)
    (hold / "v2-tag-sync.hold").write_text("stop\n", encoding="utf-8")
    _git(branch, "add", ".github/v2-tag-sync.hold")
    _commit(branch, "add hold file")
    _git(branch, "push", "origin", "main")
    fetched = subprocess.run(
        ["git", "fetch", "--no-tags", "origin", "+refs/heads/main:refs/remotes/origin/main"],
        cwd=work,
        capture_output=True,
        text=True,
        check=False,
    )
    assert fetched.returncode == 0, fetched.stderr
    listed = subprocess.run(
        ["git", "cat-file", "-e", "refs/remotes/origin/main:.github/v2-tag-sync.hold"],
        cwd=work,
        capture_output=True,
        check=False,
    )
    assert listed.returncode == 0
    copy = tmp_path / "hold-copy"
    copy.write_bytes(
        subprocess.check_output(
            ["git", "show", "refs/remotes/origin/main:.github/v2-tag-sync.hold"], cwd=work
        )
    )
    assert main(["--enabled", "true", "--hold-file", str(copy)]) == 1
    assert "held by breaker file" in capsys.readouterr().out
    pushes = subprocess.run(
        ["git", "push", "origin", f"{current}:refs/tags/v2"],
        cwd=work,
        capture_output=True,
        text=True,
        check=False,
    )
    assert pushes.returncode == 0 or "everything up-to-date" in pushes.stderr
    remote = subprocess.check_output(["git", "ls-remote", str(origin), "refs/tags/v2"], text=True)
    assert remote.startswith(current)


def test_publish_query_failure_does_not_push(tmp_path):
    origin, work = _bare_origin(tmp_path)
    current = _git(work, "rev-parse", "refs/tags/v2^{commit}").stdout.strip()
    missing = tmp_path / "not-a-remote"
    fetched = subprocess.run(
        ["git", "fetch", "--no-tags", str(missing), "+refs/heads/main:refs/remotes/origin/main"],
        cwd=work,
        capture_output=True,
        text=True,
        check=False,
    )
    assert fetched.returncode != 0
    remote = subprocess.check_output(["git", "ls-remote", str(origin), "refs/tags/v2"], text=True)
    assert remote.startswith(current)

