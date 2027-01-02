"""Tests for .github/actions/file-size-advisory and its gate-v2.yml wiring."""

from __future__ import annotations

import base64
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import yaml


REPO_ROOT = Path(__file__).resolve().parents[1]
ACTION_DIR = REPO_ROOT / ".github" / "actions" / "file-size-advisory"
ACTION_YML = ACTION_DIR / "action.yml"
SCRIPT = ACTION_DIR / "measure_file_size.py"
WORKFLOW_YML = REPO_ROOT / ".github" / "workflows" / "gate-v2.yml"


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=repo,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
    )
    return proc.stdout.decode("utf-8").strip()


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    _git(path, "config", "user.email", "test@example.invalid")
    _git(path, "config", "user.name", "Test User")
    return path


def _commit_files(repo: Path, files: dict[str, bytes | str], message: str) -> str:
    for rel, content in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            target.write_bytes(content)
        else:
            target.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", message)
    return _git(repo, "rev-parse", "HEAD")


def _code_lines(count: int, prefix: str = "line") -> str:
    return "".join(f"{prefix}_{i} = {i}\n" for i in range(count))


def _run_advisory(
    repo: Path,
    merge_base_sha: str,
    head_sha: str,
    tmp_path: Path,
    *,
    summary_path: Path | None = None,
) -> tuple[subprocess.CompletedProcess[str], dict]:
    output_path = tmp_path / "advisory.json"
    cmd = [
        sys.executable,
        str(SCRIPT),
        "--repo",
        str(repo),
        "--merge-base-sha",
        merge_base_sha,
        "--head-sha",
        head_sha,
        "--output",
        str(output_path),
    ]
    env = dict(os.environ)
    if summary_path is not None:
        env["GITHUB_STEP_SUMMARY"] = str(summary_path)
    else:
        env.pop("GITHUB_STEP_SUMMARY", None)
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)
    assert output_path.is_file(), f"missing output JSON; stdout={proc.stdout!r} stderr={proc.stderr!r}"
    raw_text = output_path.read_text(encoding="utf-8")
    assert raw_text.isascii(), "advisory JSON must be pure ASCII"
    return proc, json.loads(raw_text)


def test_prod_and_test_threshold_boundaries(tmp_path: Path):
    repo = _init_repo(tmp_path / "repo")
    base = _commit_files(
        repo,
        {
            "src/prod_at_cap.py": _code_lines(1300, "pa"),
            "src/prod_over_cap.py": _code_lines(1300, "po"),
            "src/prod_cross.py": _code_lines(1190, "pc"),
            "src/prod_shrink.py": _code_lines(1500, "ps"),
            "tests/test_at_cap.py": _code_lines(1600, "ta"),
            "tests/test_over_cap.py": _code_lines(1600, "to"),
            "tests/test_cross.py": _code_lines(1490, "tc"),
            "tests/test_shrink.py": _code_lines(1800, "ts"),
        },
        "base",
    )
    head = _commit_files(
        repo,
        {
            "src/prod_new_exact.py": _code_lines(1200, "pn0"),
            "src/prod_new_over.py": _code_lines(1201, "pn1"),
            "src/prod_at_cap.py": _code_lines(1420, "pa"),
            "src/prod_over_cap.py": _code_lines(1421, "po"),
            "src/prod_cross.py": _code_lines(1210, "pc"),
            "src/prod_shrink.py": _code_lines(1300, "ps"),
            "tests/test_new_exact.py": _code_lines(1500, "tn0"),
            "tests/test_new_over.py": _code_lines(1501, "tn1"),
            "tests/test_at_cap.py": _code_lines(1850, "ta"),
            "tests/test_over_cap.py": _code_lines(1851, "to"),
            "tests/test_cross.py": _code_lines(1510, "tc"),
            "tests/test_shrink.py": _code_lines(1550, "ts"),
        },
        "head",
    )

    summary = tmp_path / "summary.md"
    proc, payload = _run_advisory(repo, base, head, tmp_path, summary_path=summary)
    assert proc.returncode == 0
    assert payload["schema"] == "file-size-advisory/v1"
    assert payload["status"] == "alert"
    assert payload["thresholds"] == {
        "prod_soft_lines": 1200,
        "prod_net_growth_cap": 120,
        "test_soft_lines": 1500,
        "test_net_growth_cap": 250,
    }
    assert payload["truncated"] is False
    assert payload["likely_move_count"] == 0
    assert payload["alert_count"] == 6
    assert payload["non_move_alert_count"] == 6

    by_path = {a["path"]: a for a in payload["alerts"]}
    assert set(by_path) == {
        "src/prod_new_over.py",
        "src/prod_over_cap.py",
        "src/prod_cross.py",
        "tests/test_new_over.py",
        "tests/test_over_cap.py",
        "tests/test_cross.py",
    }
    assert by_path["src/prod_new_over.py"]["rule"] == "new_over_soft_line"
    assert by_path["src/prod_new_over.py"]["kind"] == "prod"
    assert by_path["src/prod_over_cap.py"]["rule"] == "existing_over_growth_cap"
    assert by_path["src/prod_over_cap.py"]["delta"] == 121
    assert by_path["src/prod_cross.py"]["rule"] == "crossed_soft_line"
    assert by_path["src/prod_cross.py"]["delta"] == 20
    assert by_path["tests/test_new_over.py"]["rule"] == "new_over_soft_line"
    assert by_path["tests/test_new_over.py"]["kind"] == "test"
    assert by_path["tests/test_over_cap.py"]["rule"] == "existing_over_growth_cap"
    assert by_path["tests/test_over_cap.py"]["delta"] == 251
    assert by_path["tests/test_cross.py"]["rule"] == "crossed_soft_line"
    assert by_path["tests/test_cross.py"]["delta"] == 20

    summary_text = summary.read_text(encoding="utf-8")
    assert summary_text.isascii()
    assert "### File size advisory (non-blocking)" in summary_text
    assert "non-move: 6" in summary_text


def test_plain_rename_preserves_baseline(tmp_path: Path):
    repo = _init_repo(tmp_path / "repo")
    base_content = _code_lines(1400, "ren")
    base = _commit_files(
        repo,
        {
            "src/old_ok.py": base_content,
            "src/old_grow.py": _code_lines(1400, "rg"),
        },
        "base",
    )
    _git(repo, "mv", "src/old_ok.py", "src/new_ok.py")
    (repo / "src/new_ok.py").write_text(base_content + _code_lines(20, "extra_ok"), encoding="utf-8")
    _git(repo, "mv", "src/old_grow.py", "src/new_grow.py")
    (repo / "src/new_grow.py").write_text(_code_lines(1400, "rg") + _code_lines(150, "extra_g"), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "rename")
    head = _git(repo, "rev-parse", "HEAD")

    proc, payload = _run_advisory(repo, base, head, tmp_path)
    assert proc.returncode == 0
    assert payload["alert_count"] == 1
    alert = payload["alerts"][0]
    assert alert["path"] == "src/new_grow.py"
    assert alert["change"] == "renamed"
    assert alert["old_path"] == "src/old_grow.py"
    assert alert["old_lines"] == 1400
    assert alert["new_lines"] == 1550
    assert alert["delta"] == 150
    assert alert["rule"] == "existing_over_growth_cap"


def test_compat_shim_split_marked_as_likely_move(tmp_path: Path):
    """LegacyReportSummary#174 shape: old 1550-line file shrunk to 8-line shim + 1545-line new file."""
    repo = _init_repo(tmp_path / "repo")
    moved_body = _code_lines(1545, "summary_impl")
    old_full = _code_lines(5, "header") + moved_body
    base = _commit_files(repo, {"src/old_service.py": old_full}, "base")

    shim = (
        '"""Compatibility re-export."""\n'
        "from src.new_service import *\n"
        "# shim line 3\n"
        "# shim line 4\n"
        "# shim line 5\n"
        "# shim line 6\n"
        "# shim line 7\n"
        "# shim line 8\n"
    )
    head = _commit_files(
        repo,
        {
            "src/old_service.py": shim,
            "src/new_service.py": moved_body,
        },
        "split with compat shim",
    )

    summary = tmp_path / "summary.md"
    proc, payload = _run_advisory(repo, base, head, tmp_path, summary_path=summary)
    assert proc.returncode == 0
    assert payload["status"] == "alert"
    assert payload["alert_count"] == 1
    assert payload["likely_move_count"] == 1
    assert payload["non_move_alert_count"] == 0
    alert = payload["alerts"][0]
    assert alert["path"] == "src/new_service.py"
    assert alert["rule"] == "new_over_soft_line"
    assert alert["likely_move"] is True
    assert alert["moved_from"] == "src/old_service.py"
    assert alert["similarity"] is not None and alert["similarity"] >= 0.9
    assert "likely move from" in summary.read_text(encoding="utf-8")


def test_duplicate_copy_and_small_edit_not_marked_as_likely_move(tmp_path: Path):
    repo = _init_repo(tmp_path / "repo")
    body = _code_lines(1545, "dup_impl")
    base = _commit_files(
        repo,
        {
            "src/original.py": body,
            "src/slightly_edited.py": _code_lines(1550, "edit_impl"),
        },
        "base",
    )
    head = _commit_files(
        repo,
        {
            "src/copy_exact.py": body,
            "src/slightly_edited.py": _code_lines(1530, "edit_impl"),
            "src/copy_after_small_edit.py": _code_lines(1545, "edit_impl"),
        },
        "copy without shrinking donor",
    )

    proc, payload = _run_advisory(repo, base, head, tmp_path)
    assert proc.returncode == 0
    assert payload["alert_count"] == 2
    assert payload["likely_move_count"] == 0
    assert payload["non_move_alert_count"] == 2
    for alert in payload["alerts"]:
        assert alert["likely_move"] is False
        assert alert["moved_from"] is None


def test_delete_plus_unrelated_large_file_not_marked_as_likely_move(tmp_path: Path):
    repo = _init_repo(tmp_path / "repo")
    base = _commit_files(repo, {"src/retired.py": _code_lines(1550, "old_unique")}, "base")
    (repo / "src/retired.py").unlink()
    head = _commit_files(repo, {"src/brand_new.py": _code_lines(1545, "new_unrelated")}, "replace")

    proc, payload = _run_advisory(repo, base, head, tmp_path)
    assert proc.returncode == 0
    assert payload["alert_count"] == 1
    assert payload["likely_move_count"] == 0
    assert payload["non_move_alert_count"] == 1
    assert payload["alerts"][0]["likely_move"] is False


def test_exclusions_and_no_comment_header_exemption(tmp_path: Path):
    repo = _init_repo(tmp_path / "repo")
    base = _commit_files(repo, {"README.md": "init\n"}, "base")
    head = _commit_files(
        repo,
        {
            "tests/fixtures/big.py": _code_lines(1600, "fix"),
            "src/migrations/0001_init.py": _code_lines(1600, "mig"),
            "data/big.json": "{\n" + '  "k": 1,\n' * 1600 + '  "end": 1\n}\n',
            "assets/blob.dat": b"\x00\x01\x02" + b"\n" * 1600,
            "src/fake_generated.py": "# @generated\n" + _code_lines(1250, "gen"),
            "src/fake_do_not_edit.py": "# DO NOT EDIT\n" + _code_lines(1250, "dne"),
        },
        "exclusions",
    )

    proc, payload = _run_advisory(repo, base, head, tmp_path)
    assert proc.returncode == 0
    assert payload["alert_count"] == 2
    assert {a["path"] for a in payload["alerts"]} == {
        "src/fake_generated.py",
        "src/fake_do_not_edit.py",
    }


def test_special_paths_and_offline_shallow_two_commit_repo(tmp_path: Path):
    origin = _init_repo(tmp_path / "origin")
    _commit_files(origin, {"init.py": "x = 0\n"}, "ancestor")
    base = _commit_files(origin, {"base.py": "x = 1\n"}, "merge-base")
    head = _commit_files(
        origin,
        {
            "-leading-dash.py": _code_lines(1205, "dash"),
            "src/with spaces.py": _code_lines(1205, "space"),
            "src/\u4e2d\u6587\u6a21\u5757.py": _code_lines(1205, "uni"),
        },
        "head with special paths",
    )

    # Create a shallow local clone with NO remote and only merge-base + head commits.
    shallow = _init_repo(tmp_path / "shallow")
    _git(shallow, "fetch", "--no-tags", "--depth=1", f"file://{origin}", base)
    _git(shallow, "fetch", "--no-tags", "--depth=1", f"file://{origin}", head)
    _git(shallow, "checkout", "--force", "--detach", head)
    assert _git(shallow, "remote") == ""

    proc, payload = _run_advisory(shallow, base, head, tmp_path)
    assert proc.returncode == 0
    assert payload["status"] == "alert"
    assert payload["alert_count"] == 3
    assert {a["path"] for a in payload["alerts"]} == {
        "-leading-dash.py",
        "src/with spaces.py",
        "src/\u4e2d\u6587\u6a21\u5757.py",
    }


def test_ok_status_does_not_write_step_summary(tmp_path: Path):
    repo = _init_repo(tmp_path / "repo")
    base = _commit_files(repo, {"src/a.py": _code_lines(10, "a")}, "base")
    head = _commit_files(repo, {"src/a.py": _code_lines(20, "a")}, "head")

    summary = tmp_path / "summary.md"
    proc, payload = _run_advisory(repo, base, head, tmp_path, summary_path=summary)
    assert proc.returncode == 0
    assert payload["status"] == "ok"
    assert payload["alert_count"] == 0
    assert not summary.exists()


def test_missing_or_invalid_sha_returns_unavailable(tmp_path: Path):
    repo = _init_repo(tmp_path / "repo")
    base = _commit_files(repo, {"a.py": "x = 1\n"}, "base")

    for mb, hd, reason in (
        ("", base, "invalid_sha"),
        ("not-a-sha", base, "invalid_sha"),
        ("0" * 40, base, "commit_missing"),
        (base, "f" * 40, "commit_missing"),
    ):
        proc, payload = _run_advisory(repo, mb, hd, tmp_path)
        assert proc.returncode == 0
        assert payload["schema"] == "file-size-advisory/v1"
        assert payload["status"] == "unavailable"
        assert payload["reason"] == reason
        assert payload["alerts"] == []


def test_truncates_alerts_over_twenty(tmp_path: Path):
    repo = _init_repo(tmp_path / "repo")
    base = _commit_files(repo, {"init.py": "x = 0\n"}, "base")
    many_files = {f"src/mod_{i:02d}.py": _code_lines(1201 + i, f"m{i}") for i in range(25)}
    head = _commit_files(repo, many_files, "many large files")

    summary = tmp_path / "summary.md"
    proc, payload = _run_advisory(repo, base, head, tmp_path, summary_path=summary)
    assert proc.returncode == 0
    assert payload["status"] == "alert"
    assert payload["alert_count"] == 25
    assert payload["non_move_alert_count"] == 25
    assert payload["truncated"] is True
    assert len(payload["alerts"]) == 20
    # Largest deltas retained first.
    assert payload["alerts"][0]["path"] == "src/mod_24.py"
    assert "5 more alert(s) omitted" in summary.read_text(encoding="utf-8")


def test_action_wrapper_maps_status_and_survives_script_crash(tmp_path: Path):
    action = yaml.safe_load(ACTION_YML.read_text(encoding="utf-8"))
    step = action["runs"]["steps"][0]
    run_script = step["run"]

    # Case 1: script writes alert JSON and exits 0.
    fake_dir = tmp_path / "fake_ok"
    fake_dir.mkdir()
    (fake_dir / "measure_file_size.py").write_text(
        "import json, sys\n"
        "out = sys.argv[sys.argv.index('--output') + 1]\n"
        "open(out, 'w', encoding='utf-8').write(json.dumps({'schema': 'file-size-advisory/v1', 'status': 'alert'}))\n",
        encoding="utf-8",
    )
    out_file = tmp_path / "ok.json"
    gh_out = tmp_path / "gh_out_1"
    gh_out.write_text("", encoding="utf-8")
    res = subprocess.run(
        ["bash", "-e", "-c", run_script],
        env={
            **os.environ,
            "HEAD_SHA": "a" * 40,
            "MERGE_BASE_SHA": "b" * 40,
            "OUTPUT_PATH": str(out_file),
            "GITHUB_ACTION_PATH": str(fake_dir),
            "GITHUB_OUTPUT": str(gh_out),
            "RUNNER_TEMP": str(tmp_path),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0
    assert gh_out.read_text(encoding="utf-8") == "status=alert\n"

    # Case 2: script crashes with exit code 42 without writing output.
    crash_dir = tmp_path / "fake_crash"
    crash_dir.mkdir()
    (crash_dir / "measure_file_size.py").write_text("raise SystemExit(42)\n", encoding="utf-8")
    gh_out_2 = tmp_path / "gh_out_2"
    gh_out_2.write_text("", encoding="utf-8")
    res2 = subprocess.run(
        ["bash", "-e", "-c", run_script],
        env={
            **os.environ,
            "HEAD_SHA": "a" * 40,
            "MERGE_BASE_SHA": "b" * 40,
            "OUTPUT_PATH": str(tmp_path / "never-written.json"),
            "GITHUB_ACTION_PATH": str(crash_dir),
            "GITHUB_OUTPUT": str(gh_out_2),
            "RUNNER_TEMP": str(tmp_path),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert res2.returncode == 0
    assert gh_out_2.read_text(encoding="utf-8") == "status=unavailable\n"


def test_gate_v2_preflight_wires_non_blocking_advisory(tmp_path: Path):
    workflow = yaml.safe_load(WORKFLOW_YML.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["preflight"]["steps"]

    checkout = next(
        s for s in steps if s.get("name") == "Checkout gate preflight actions at this workflow's own commit"
    )
    sparse = [line.strip() for line in checkout["env"]["GATE_CHECKOUT_SPARSE"].splitlines() if line.strip()]
    assert ".github/actions/file-size-advisory" in sparse

    advisory_idx = next(i for i, s in enumerate(steps) if s.get("id") == "file-size-advisory")
    size_idx = next(i for i, s in enumerate(steps) if s.get("id") == "pr-size-preflight")
    assert size_idx < advisory_idx
    advisory_step = steps[advisory_idx]
    assert advisory_step["continue-on-error"] is True
    assert advisory_step["timeout-minutes"] == 2
    assert advisory_step["uses"] == "./_gate-action-src/.github/actions/file-size-advisory"
    assert advisory_step["with"] == {
        "head-sha": "${{ github.event.pull_request.head.sha }}",
        "merge-base-sha": "${{ steps.pr-size-preflight.outputs.merge-base-sha }}",
    }

    result_step = next(s for s in steps if s.get("id") == "result")
    assert "file-size-advisory" not in json.dumps(result_step.get("env", {}))
    assert "result=blocked" in result_step["run"]
    assert "result=unavailable" in result_step["run"]

    # Execute the real Publish preflight result script across advisory states.
    base_size_payload = {"preflight_result": "success", "diff_lines": 10}
    cases = [
        ("ok", {"schema": "file-size-advisory/v1", "status": "ok", "alert_count": 0}, "ok"),
        ("alert", {"schema": "file-size-advisory/v1", "status": "alert", "alert_count": 1}, "alert"),
        ("unavailable", {"schema": "file-size-advisory/v1", "status": "unavailable", "reason": "commit_missing"}, "unavailable"),
        ("missing", None, "unavailable"),
        ("corrupt", "{not-json", "unavailable"),
        ("wrong_schema", {"schema": "other/v9", "status": "ok"}, "unavailable"),
        ("lone_surrogate", '{"schema":"file-size-advisory/v1","status":"alert","alerts":[{"path":"bad\\udc80.py"}]}', "unavailable"),
    ]
    for label, advisory_value, expected_status in cases:
        run_dir = tmp_path / label
        run_dir.mkdir()
        (run_dir / "pr-size-preflight.json").write_text(json.dumps(base_size_payload), encoding="utf-8")
        adv_file = run_dir / "file-size-advisory.json"
        if isinstance(advisory_value, dict):
            adv_file.write_text(json.dumps(advisory_value), encoding="utf-8")
        elif isinstance(advisory_value, str):
            adv_file.write_text(advisory_value, encoding="utf-8")
        gh_out = run_dir / "gh_output"
        gh_out.write_text("", encoding="utf-8")

        proc = subprocess.run(
            ["bash", "-euo", "pipefail", "-c", result_step["run"]],
            env={
                **os.environ,
                "RUNNER_TEMP": str(run_dir),
                "GITHUB_OUTPUT": str(gh_out),
                "SECRET_OUTCOME": "success",
                "SECRET_STATUS": "success",
                "SIZE_OUTCOME": "success",
                "SIZE_STATUS": "success",
                "SECURITY_OUTCOME": "success",
                "SECURITY_STATUS": "success",
            },
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"{label}: {proc.stderr}"
        outputs = dict(
            line.split("=", 1) for line in gh_out.read_text(encoding="utf-8").splitlines() if "=" in line
        )
        assert outputs["preflight_result"] == "success", label
        assert outputs["preflight_reason"] == "none", label
        ledger = json.loads(base64.b64decode(outputs["preflight_json_b64"]).decode("utf-8"))
        assert ledger["file_size_advisory"]["schema"] == "file-size-advisory/v1"
        assert ledger["file_size_advisory"]["status"] == expected_status

    # Verify blocking verdicts remain unchanged even when advisory is ok.
    blocked_dir = tmp_path / "blocked"
    blocked_dir.mkdir()
    (blocked_dir / "pr-size-preflight.json").write_text(
        json.dumps({"preflight_result": "blocked"}), encoding="utf-8"
    )
    (blocked_dir / "file-size-advisory.json").write_text(
        json.dumps({"schema": "file-size-advisory/v1", "status": "ok"}), encoding="utf-8"
    )
    gh_out = blocked_dir / "gh_output"
    gh_out.write_text("", encoding="utf-8")
    proc = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", result_step["run"]],
        env={
            **os.environ,
            "RUNNER_TEMP": str(blocked_dir),
            "GITHUB_OUTPUT": str(gh_out),
            "SECRET_OUTCOME": "success",
            "SECRET_STATUS": "success",
            "SIZE_OUTCOME": "failure",
            "SIZE_STATUS": "blocked",
            "SECURITY_OUTCOME": "success",
            "SECURITY_STATUS": "success",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    outputs = dict(line.split("=", 1) for line in gh_out.read_text(encoding="utf-8").splitlines() if "=" in line)
    assert outputs["preflight_result"] == "blocked"
    assert outputs["preflight_reason"] == "size_blocked"


def _load_measure_module():
    spec = importlib.util.spec_from_file_location("measure_file_size_test", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_newline_filename_does_not_desync_batch_protocol(tmp_path: Path):
    repo = _init_repo(tmp_path / "repo")
    base = _commit_files(repo, {"init.py": "x = 0\n"}, "base")
    nl_path = "src/first\nsecond.py"
    head = _commit_files(
        repo,
        {
            nl_path: _code_lines(1205, "nl_file"),
            "src/after_newline.py": _code_lines(1210, "after_nl"),
        },
        "files including newline path",
    )

    proc, payload = _run_advisory(repo, base, head, tmp_path)
    assert proc.returncode == 0
    assert payload["status"] == "alert"
    assert payload["alert_count"] == 2
    by_path = {a["path"]: a for a in payload["alerts"]}
    assert by_path[nl_path]["new_lines"] == 1205
    assert by_path["src/after_newline.py"]["new_lines"] == 1210


def test_non_utf8_filename_produces_valid_utf8_for_ledger_publish(tmp_path: Path):
    repo = _init_repo(tmp_path / "repo")
    base = _commit_files(repo, {"init.py": "x = 0\n"}, "base")

    blob_bytes = _code_lines(1205, "nonutf").encode("ascii")
    blob_oid = subprocess.check_output(
        ["git", "hash-object", "-w", "--stdin"],
        cwd=repo,
        input=blob_bytes,
    ).decode("ascii").strip()
    raw_name = b"src/bad_\x80\xff.py"
    index_entry = f"100644 blob {blob_oid}\t".encode("ascii") + raw_name + b"\0"
    subprocess.run(
        ["git", "update-index", "--add", "-z", "--index-info"],
        cwd=repo,
        input=index_entry,
        check=True,
    )
    tree_oid = _git(repo, "write-tree")
    head = _git(repo, "commit-tree", tree_oid, "-p", base, "-m", "non-utf8 path")

    proc, payload = _run_advisory(repo, base, head, tmp_path)
    assert proc.returncode == 0
    assert payload["status"] == "alert"
    assert payload["alert_count"] == 1
    reported_path = payload["alerts"][0]["path"]
    assert "\ufffd" in reported_path
    # Must round-trip cleanly with ensure_ascii=False + UTF-8 (matching gate-v2.yml).
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    assert "\ufffd".encode("utf-8") in encoded
    assert not any(0xD800 <= ord(ch) <= 0xDFFF for ch in reported_path)

    # Also verify Publish preflight result accepts this real producer output.
    workflow = yaml.safe_load(WORKFLOW_YML.read_text(encoding="utf-8"))
    result_step = next(s for s in workflow["jobs"]["preflight"]["steps"] if s.get("id") == "result")
    run_dir = tmp_path / "publish_non_utf8"
    run_dir.mkdir()
    (run_dir / "pr-size-preflight.json").write_text(json.dumps({"preflight_result": "success"}), encoding="utf-8")
    (run_dir / "file-size-advisory.json").write_text((tmp_path / "advisory.json").read_text(encoding="utf-8"), encoding="utf-8")
    gh_out = run_dir / "gh_output"
    gh_out.write_text("", encoding="utf-8")
    pub = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", result_step["run"]],
        env={
            **os.environ,
            "RUNNER_TEMP": str(run_dir),
            "GITHUB_OUTPUT": str(gh_out),
            "SECRET_OUTCOME": "success",
            "SECRET_STATUS": "success",
            "SIZE_OUTCOME": "success",
            "SIZE_STATUS": "success",
            "SECURITY_OUTCOME": "success",
            "SECURITY_STATUS": "success",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert pub.returncode == 0, pub.stderr
    outputs = dict(line.split("=", 1) for line in gh_out.read_text(encoding="utf-8").splitlines() if "=" in line)
    assert outputs["preflight_result"] == "success"
    ledger = json.loads(base64.b64decode(outputs["preflight_json_b64"]).decode("utf-8"))
    assert ledger["file_size_advisory"]["status"] == "alert"


def test_single_donor_consumed_once_for_duplicate_copies(tmp_path: Path):
    # Case A: compat-shim shrink keeps both copies as A entries so the consumable
    # donor pool itself is exercised (first copy consumes budget, second is flagged).
    repo = _init_repo(tmp_path / "repo_shim")
    body = _code_lines(1500, "dup_donor")
    base = _commit_files(repo, {"src/donor.py": body}, "base")
    head = _commit_files(
        repo,
        {
            "src/donor.py": "# re-export shim\n",
            "src/copy_a.py": body,
            "src/copy_b.py": body,
        },
        "shrink one and add two identical copies",
    )

    proc, payload = _run_advisory(repo, base, head, tmp_path)
    assert proc.returncode == 0
    assert payload["alert_count"] == 2
    assert payload["likely_move_count"] == 1
    assert payload["non_move_alert_count"] == 1
    by_path = {a["path"]: a for a in payload["alerts"]}
    assert by_path["src/copy_a.py"]["likely_move"] is True
    assert by_path["src/copy_a.py"]["moved_from"] == "src/donor.py"
    assert by_path["src/copy_b.py"]["likely_move"] is False
    assert by_path["src/copy_b.py"]["moved_from"] is None

    # Case B: deleting one donor and adding two identical copies pairs one via
    # git -M (no alert) and reports the duplicate as a non-move alert.
    repo2 = _init_repo(tmp_path / "repo_del")
    base2 = _commit_files(repo2, {"src/donor.py": body}, "base")
    (repo2 / "src/donor.py").unlink()
    head2 = _commit_files(
        repo2,
        {"src/copy_a.py": body, "src/copy_b.py": body},
        "delete one and add two identical copies",
    )
    proc2, payload2 = _run_advisory(repo2, base2, head2, tmp_path)
    assert proc2.returncode == 0
    assert payload2["alert_count"] == 1
    assert payload2["likely_move_count"] == 0
    assert payload2["non_move_alert_count"] == 1
    assert payload2["alerts"][0]["path"] == "src/copy_b.py"
    assert payload2["alerts"][0]["likely_move"] is False


def test_single_donor_disjoint_one_to_two_split_both_likely_move(tmp_path: Path):
    repo = _init_repo(tmp_path / "repo")
    part_a = _code_lines(1250, "part_a_line")
    part_b = _code_lines(1250, "part_b_line")
    base = _commit_files(repo, {"src/monolith.py": part_a + part_b}, "base")
    head = _commit_files(
        repo,
        {
            "src/monolith.py": "# re-export shim\n",
            "src/part_a.py": part_a,
            "src/part_b.py": part_b,
        },
        "split one monolith into two disjoint modules",
    )

    proc, payload = _run_advisory(repo, base, head, tmp_path)
    assert proc.returncode == 0
    assert payload["alert_count"] == 2
    assert payload["likely_move_count"] == 2
    assert payload["non_move_alert_count"] == 0
    for alert in payload["alerts"]:
        assert alert["likely_move"] is True
        assert alert["moved_from"] == "src/monolith.py"


def test_move_similarity_requires_seventy_percent_overlap(tmp_path: Path):
    repo = _init_repo(tmp_path / "repo")
    shared = _code_lines(900, "shared_impl")  # 900 / 1500 = 0.60 < 0.70
    unique_old = _code_lines(600, "old_only")
    unique_new = _code_lines(600, "new_only")
    base = _commit_files(repo, {"src/old_source.py": shared + unique_old}, "base")
    head = _commit_files(
        repo,
        {
            "src/old_source.py": "# re-export shim\n",
            "src/new_target.py": shared + unique_new,
        },
        "partial overlap",
    )

    proc, payload = _run_advisory(repo, base, head, tmp_path)
    assert proc.returncode == 0
    assert payload["alert_count"] == 1
    assert payload["likely_move_count"] == 0
    assert payload["non_move_alert_count"] == 1
    assert payload["alerts"][0]["likely_move"] is False


def test_streaming_metadata_and_similarity_size_cap(tmp_path: Path, monkeypatch):
    module = _load_measure_module()
    repo = _init_repo(tmp_path / "repo")
    # Build > 64 KiB file without trailing newline (spans multiple stream chunks).
    chunked_content = "".join(f"item_{i:05d} = '{'x' * 50}'\n" for i in range(1250)) + "final_line_no_nl"
    assert len(chunked_content.encode("utf-8")) > module.STREAM_CHUNK_BYTES

    base = _commit_files(repo, {"src/donor.py": chunked_content}, "base")
    head = _commit_files(
        repo,
        {
            "src/donor.py": "# re-export shim\n",
            "src/big_new.py": chunked_content,
        },
        "big move",
    )

    # Force similarity cap below this file's size to verify Pass 2 is skipped while
    # Pass 1 streaming line count alert is preserved.
    monkeypatch.setattr(module, "MAX_BLOB_BYTES_FOR_SIMILARITY", 1024)
    result = module.measure_file_size(repo, base, head)
    assert result["status"] == "alert"
    assert result["alert_count"] == 1
    alert = result["alerts"][0]
    assert alert["path"] == "src/big_new.py"
    assert alert["new_lines"] == 1251
    assert alert["rule"] == "new_over_soft_line"
    assert alert["likely_move"] is False
    assert alert["similarity"] is None


def test_git_timeout_returns_unavailable(tmp_path: Path, monkeypatch):
    module = _load_measure_module()
    repo = _init_repo(tmp_path / "repo")
    base = _commit_files(repo, {"a.py": "x = 1\n"}, "base")

    def _timeout_run(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd=args[0], timeout=0.01)

    monkeypatch.setattr(module.subprocess, "run", _timeout_run)
    result = module.measure_file_size(repo, base, base, timeout=0.01)
    assert result["schema"] == "file-size-advisory/v1"
    assert result["status"] == "unavailable"
    assert result["reason"] == "timeout"
    assert result["alerts"] == []
