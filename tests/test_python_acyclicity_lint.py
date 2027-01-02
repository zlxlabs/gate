"""Tests for .github/actions/python-acyclicity-lint and its gate-v2.yml wiring."""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
ACTION_DIR = REPO_ROOT / ".github" / "actions" / "python-acyclicity-lint"
SCRIPT = ACTION_DIR / "check_cycles.py"
ACTION_YML = ACTION_DIR / "action.yml"
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "gate-v2.yml"
DEFAULT_CONFIG = json.dumps({
    "schema_version": 1,
    "roots": [{"package_root": ".", "scan_dir": "src"}],
    "exclude_dirs": ["src/vendor"],
}) + "\n"


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=True,
    )
    return proc.stdout.strip()


def _init_repo(tmp_path: Path, files: dict[str, str | bytes]) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "--quiet", "-b", "main")
    _git(repo, "config", "user.email", "tester@example.invalid")
    _git(repo, "config", "user.name", "Tester")
    return repo, _commit_files(repo, files, "base")


def _commit_files(
    repo: Path,
    files: dict[str, str | bytes],
    message: str,
    *,
    remove: tuple[str, ...] = (),
) -> str:
    for rel in remove:
        target = repo / rel
        if target.exists() or target.is_symlink():
            target.unlink()
    for rel, content in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            target.write_bytes(content)
        else:
            target.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "--quiet", "--allow-empty", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _run_cli(
    repo: Path,
    base: str,
    head: str,
    out_path: Path | None = None,
    *,
    local: bool = False,
) -> tuple[subprocess.CompletedProcess[str], dict]:
    cmd = [sys.executable, str(SCRIPT), "--repo", str(repo)]
    if local:
        cmd.extend(["--base", base])
        if head:
            cmd.extend(["--head", head])
    else:
        cmd.extend(["--merge-base-sha", base, "--head-sha", head])
    if out_path is not None:
        cmd.extend(["--output", str(out_path)])
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    payload = json.loads(out_path.read_text(encoding="utf-8")) if out_path and out_path.is_file() else {}
    return proc, payload


def _run_action_step(tmp_path: Path, repo: Path, base_sha: str, head_sha: str) -> tuple[subprocess.CompletedProcess[str], dict[str, str], dict]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    action = yaml.safe_load(ACTION_YML.read_text(encoding="utf-8"))
    step = action["runs"]["steps"][0]
    gh_out = tmp_path / "action-gh-output"
    gh_out.write_text("", encoding="utf-8")
    out_json = tmp_path / "python-acyclicity.json"
    env = {
        **os.environ,
        "GITHUB_ACTION_PATH": str(ACTION_DIR),
        "GITHUB_OUTPUT": str(gh_out),
        "RUNNER_TEMP": str(tmp_path),
        "HEAD_SHA": head_sha,
        "MERGE_BASE_SHA": base_sha,
        "OUTPUT_PATH": str(out_json),
    }
    proc = subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", step["run"]],
        cwd=repo, env=env, capture_output=True, text=True, check=False,
    )
    outputs = dict(line.split("=", 1) for line in gh_out.read_text(encoding="utf-8").splitlines() if "=" in line)
    payload = json.loads(out_json.read_text(encoding="utf-8")) if out_json.is_file() else {}
    return proc, outputs, payload


def test_skipped_when_config_absent(tmp_path: Path):
    repo, base = _init_repo(tmp_path, {
        "src/a.py": "import src.b\n",
        "src/b.py": "import src.a\n",
    })
    head = _commit_files(repo, {"src/c.py": "x = 1\n"}, "touch")
    proc, payload = _run_cli(repo, base, head, tmp_path / "out.json")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert payload["schema"] == "python-acyclicity/v1"
    assert payload["status"] == "skipped"
    assert payload["reason"] == "config_absent"


@pytest.mark.parametrize(
    ("label", "new_files"),
    [
        ("top_level", {"src/a.py": "import src.b\n", "src/b.py": "import src.a\n"}),
        ("lazy_function", {"src/a.py": "def f():\n    import src.b\n", "src/b.py": "import src.a\n"}),
        ("try_except", {"src/a.py": "try:\n    pass\nexcept Exception:\n    import src.b\n", "src/b.py": "import src.a\n"}),
        ("match_case", {"src/a.py": "def f(x):\n    match x:\n        case 1:\n            import src.b\n", "src/b.py": "import src.a\n"}),
        ("relative_import", {"src/__init__.py": "", "src/a.py": "from . import b\n", "src/b.py": "from . import a\n"}),
        (
            "cross_package_parent_init",
            {
                "src/__init__.py": "",
                "src/pkga/__init__.py": "from src.pkgb import mod\n",
                "src/pkgb/__init__.py": "x = 1\n",
                "src/pkgb/mod.py": "from src.pkga import helper\n",
                "src/pkga/helper.py": "",
            },
        ),
        (
            "init_runtime_attr_distinguishes_submodule",
            {
                "src/__init__.py": "",
                "src/pkg/__init__.py": "from src.pkg import a\nsub = 123\n",
                "src/pkg/a.py": "from src.pkg import sub\n",
                "src/pkg/sub.py": "",
            },
        ),
    ],
)
def test_new_cycle_fails(tmp_path: Path, label: str, new_files: dict[str, str]):
    repo, base = _init_repo(tmp_path, {
        ".gate/python-acyclicity.json": DEFAULT_CONFIG,
        "src/__init__.py": "",
        "src/a.py": "x = 1\n",
        "src/b.py": "y = 2\n",
    })
    head = _commit_files(repo, new_files, f"add {label} cycle")
    proc, payload = _run_cli(repo, base, head, tmp_path / "out.json")
    assert proc.returncode == 1, f"{label}: {proc.stdout} {proc.stderr}"
    assert "PYTHON-ACYCLICITY-FAILED" in proc.stdout
    assert payload["status"] == "failed"
    assert payload["reason"] == "cycle_regression"
    assert payload["violations"][0]["kind"] == "new_or_expanded_scc"
    assert payload["violations"][0]["sites"]


def test_init_pure_annassign_does_not_mask_submodule(tmp_path: Path):
    repo, base = _init_repo(tmp_path, {
        ".gate/python-acyclicity.json": DEFAULT_CONFIG,
        "src/__init__.py": "",
        "src/pkg/__init__.py": "from src.pkg import a\nsub: object\n",
        "src/pkg/a.py": "x = 1\n",
        "src/pkg/sub.py": "",
    })
    head = _commit_files(repo, {"src/pkg/a.py": "from src.pkg import sub\n"}, "import submodule")
    proc, payload = _run_cli(repo, base, head, tmp_path / "out.json")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert payload["status"] == "ok"


def test_existing_cycle_ratchet_invariants(tmp_path: Path):
    base_files = {
        ".gate/python-acyclicity.json": DEFAULT_CONFIG,
        "src/a.py": "def f():\n    import src.b\n",
        "src/b.py": "import src.a\n",
        "src/c.py": "x = 1\n",
        "src/d.py": "import src.e\n",
        "src/e.py": "import src.d\n",
    }
    repo, base = _init_repo(tmp_path, base_files)

    # Unchanged cycle + line number shift passes.
    shifted = _commit_files(repo, {"src/a.py": "\n\ndef f():\n    import src.b\n"}, "shift")
    proc, payload = _run_cli(repo, base, shifted, tmp_path / "shifted.json")
    assert proc.returncode == 0 and payload["status"] == "ok"

    # Adding a new module into existing SCC fails.
    expanded = _commit_files(repo, {
        "src/a.py": "def f():\n    import src.c\n",
        "src/c.py": "import src.b\n",
    }, "expand")
    proc, payload = _run_cli(repo, base, expanded, tmp_path / "expanded.json")
    assert proc.returncode == 1 and payload["violations"][0]["kind"] == "new_or_expanded_scc"

    # Adding a second import site on an existing SCC edge fails.
    extra_site = _commit_files(repo, {
        "src/a.py": "def f():\n    import src.b\ndef g():\n    import src.b\n",
        "src/c.py": "x = 1\n",
    }, "extra site")
    proc, payload = _run_cli(repo, base, extra_site, tmp_path / "extra.json")
    assert proc.returncode == 1 and payload["violations"][0]["kind"] == "increased_import_sites"

    # Merging two existing SCCs fails.
    merged = _commit_files(repo, {
        "src/a.py": "def f():\n    import src.b\n    import src.d\n",
        "src/d.py": "import src.e\nimport src.a\n",
    }, "merge")
    proc, payload = _run_cli(repo, base, merged, tmp_path / "merged.json")
    assert proc.returncode == 1 and payload["violations"][0]["kind"] == "new_or_expanded_scc"

    # Adding a new edge inside an existing 3-node SCC fails.
    repo2, base2 = _init_repo(tmp_path / "tri", {
        ".gate/python-acyclicity.json": DEFAULT_CONFIG,
        "src/a.py": "import src.b\n",
        "src/b.py": "import src.c\n",
        "src/c.py": "import src.a\n",
    })
    new_edge = _commit_files(repo2, {"src/a.py": "import src.b\nimport src.c\n"}, "new edge")
    proc, payload = _run_cli(repo2, base2, new_edge, tmp_path / "new_edge.json")
    assert proc.returncode == 1 and payload["violations"][0]["kind"] == "new_edge_in_scc"

    # Removing an edge passes; re-adding it in the next commit fails (stateless ratchet).
    repo3, base3 = _init_repo(tmp_path / "ratchet", {
        ".gate/python-acyclicity.json": DEFAULT_CONFIG,
        "src/a.py": "import src.b\n",
        "src/b.py": "import src.a\n",
    })
    broken = _commit_files(repo3, {"src/b.py": "x = 1\n"}, "break")
    proc, payload = _run_cli(repo3, base3, broken, tmp_path / "broken.json")
    assert proc.returncode == 0 and payload["status"] == "ok"
    readded = _commit_files(repo3, {"src/b.py": "import src.a\n"}, "readd")
    proc, payload = _run_cli(repo3, broken, readded, tmp_path / "readded.json")
    assert proc.returncode == 1 and payload["violations"][0]["kind"] == "new_or_expanded_scc"


def test_onboarding_pr_uses_head_config_for_both_trees(tmp_path: Path):
    repo, base = _init_repo(tmp_path, {
        "src/a.py": "import src.b\n",
        "src/b.py": "import src.a\n",
    })
    onboard = _commit_files(repo, {".gate/python-acyclicity.json": DEFAULT_CONFIG}, "onboard")
    proc, payload = _run_cli(repo, base, onboard, tmp_path / "onboard.json")
    assert proc.returncode == 0 and payload["status"] == "ok"
    assert payload["base_scc_count"] == 1 and payload["head_scc_count"] == 1

    onboard_plus_cycle = _commit_files(repo, {
        "src/c.py": "import src.d\n",
        "src/d.py": "import src.c\n",
    }, "onboard+new")
    proc, payload = _run_cli(repo, base, onboard_plus_cycle, tmp_path / "onboard_fail.json")
    assert proc.returncode == 1 and payload["status"] == "failed"


def test_config_deleted_invalid_and_syntax_error_fail_closed(tmp_path: Path):
    repo, base = _init_repo(tmp_path, {
        ".gate/python-acyclicity.json": DEFAULT_CONFIG,
        "src/a.py": "x = 1\n",
    })
    deleted = _commit_files(repo, {}, "delete config", remove=(".gate/python-acyclicity.json",))
    proc, payload = _run_cli(repo, base, deleted, tmp_path / "deleted.json")
    assert proc.returncode == 1 and payload["reason"] == "config_deleted"

    for idx, bad_cfg in enumerate((
        "{not-json",
        json.dumps({"schema_version": True, "roots": [{"package_root": ".", "scan_dir": "src"}]}),
        json.dumps({"schema_version": 1, "roots": [{"package_root": "..", "scan_dir": "src"}]}),
        json.dumps({"schema_version": 1, "roots": [{"package_root": "/abs", "scan_dir": "src"}]}),
        json.dumps({"schema_version": 1, "roots": [{"package_root": ".", "scan_dir": "src"}], "extra": 1}),
    )):
        bad_head = _commit_files(repo, {".gate/python-acyclicity.json": bad_cfg}, f"bad-{idx}")
        proc, payload = _run_cli(repo, base, bad_head, tmp_path / f"bad-{idx}.json")
        assert proc.returncode == 1 and payload["reason"] == "config_invalid", (idx, payload)

    bad_syntax = _commit_files(repo, {
        ".gate/python-acyclicity.json": DEFAULT_CONFIG,
        "src/a.py": "def broken(:\n",
    }, "syntax error")
    proc, payload = _run_cli(repo, base, bad_syntax, tmp_path / "syntax.json")
    assert proc.returncode == 1 and payload["reason"] == "syntax_error"


@pytest.mark.parametrize(
    ("code_a", "expected_rc"),
    [
        ("from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    import src.b\n", 0),
        ("from typing import TYPE_CHECKING as TC\nif TC:\n    import src.b\n", 0),
        ("import typing as t\nif t.TYPE_CHECKING:\n    import src.b\n", 0),
        ("from typing import TYPE_CHECKING\nif False:\n    pass\nelif TYPE_CHECKING:\n    import src.b\n", 0),
        ("from typing import TYPE_CHECKING\nif False:\n    pass\nelse:\n    if TYPE_CHECKING:\n        import src.b\n", 0),
        ("if TYPE_CHECKING:\n    import src.b\n", 1),
        ("from typing import TYPE_CHECKING\nTYPE_CHECKING = True\nif TYPE_CHECKING:\n    import src.b\n", 1),
        ("from typing import TYPE_CHECKING\ndef f(TYPE_CHECKING):\n    return TYPE_CHECKING\nif TYPE_CHECKING:\n    import src.b\n", 1),
        ("from typing import TYPE_CHECKING\nTYPE_CHECKING: bool = True\nif TYPE_CHECKING:\n    import src.b\n", 1),
        ("import typing\ntyping.TYPE_CHECKING = True\nif typing.TYPE_CHECKING:\n    import src.b\n", 1),
        ("import typing\nsetattr(typing, 'TYPE_CHECKING', True)\nif typing.TYPE_CHECKING:\n    import src.b\n", 1),
    ],
)
def test_type_checking_guard_verification(tmp_path: Path, code_a: str, expected_rc: int):
    repo, base = _init_repo(tmp_path, {
        ".gate/python-acyclicity.json": DEFAULT_CONFIG,
        "src/a.py": "x = 1\n",
        "src/b.py": "import src.a\n",
    })
    head = _commit_files(repo, {"src/a.py": code_a}, "tc test")
    proc, payload = _run_cli(repo, base, head, tmp_path / "out.json")
    assert proc.returncode == expected_rc, f"{code_a!r} -> {payload}"


def test_exclude_dirs_and_local_cli_mode(tmp_path: Path):
    repo, base = _init_repo(tmp_path, {
        ".gate/python-acyclicity.json": DEFAULT_CONFIG,
        "src/a.py": "import src.vendor.v\n",
        "src/vendor/v.py": "import src.a\n",
    })
    head = _commit_files(repo, {"src/b.py": "x = 1\n"}, "ok")
    proc, payload = _run_cli(repo, "HEAD~1", "", tmp_path / "local.json", local=True)
    assert proc.returncode == 0 and payload["status"] == "ok"


def test_non_utf8_filename_emits_valid_ascii_json(tmp_path: Path):
    repo, base = _init_repo(tmp_path, {
        ".gate/python-acyclicity.json": DEFAULT_CONFIG,
        "src/a.py": "x = 1\n",
    })
    bad_name = b"src/bad_\x80.py"
    (repo / os.fsdecode(bad_name)).write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "--quiet", "-m", "non-utf8")
    head = _git(repo, "rev-parse", "HEAD")
    out_file = tmp_path / "nonutf8.json"
    proc, payload = _run_cli(repo, base, head, out_file)
    assert proc.returncode == 0 and payload["status"] == "ok"
    raw = out_file.read_bytes()
    raw.decode("ascii")


def test_workflow_wiring_zero_short_circuit_and_e2e_quality_block(tmp_path: Path):
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    pf_steps = workflow["jobs"]["preflight"]["steps"]
    pf_step = next(s for s in pf_steps if s.get("id") == "python-acyclicity-lint")
    assert pf_step["continue-on-error"] is True
    assert pf_step["timeout-minutes"] == 2
    assert pf_step["uses"] == "./_gate-action-src/.github/actions/python-acyclicity-lint"

    result_step = next(s for s in pf_steps if s.get("id") == "result")
    assert "python-acyclicity-lint" not in json.dumps(result_step.get("env", {}))

    q_steps = workflow["jobs"]["quality"]["steps"]
    q_step = next(s for s in q_steps if s.get("id") == "python-acyclicity-lint")
    assert q_step["continue-on-error"] is True
    assert q_step["timeout-minutes"] == 1
    assert q_step["env"]["PREFLIGHT_JSON_B64"] == "${{ needs.preflight.outputs.preflight_json_b64 }}"

    record_step = next(s for s in q_steps if s.get("id") == "caller-checks-outcome")
    assert record_step["env"]["PYTHON_ACYCLICITY_OUTCOME"] == "${{ steps.python-acyclicity-lint.outcome }}"

    # Producer action exits 0 even on failed cycle check, publishing status=failed.
    repo, base = _init_repo(tmp_path, {
        ".gate/python-acyclicity.json": DEFAULT_CONFIG,
        "src/a.py": "x = 1\n",
        "src/b.py": "y = 2\n",
    })
    head = _commit_files(repo, {"src/a.py": "import src.b\n", "src/b.py": "import src.a\n"}, "cycle")
    action_proc, action_out, acy_payload = _run_action_step(tmp_path / "run", repo, base, head)
    assert action_proc.returncode == 0
    assert action_out["status"] == "failed"
    assert acy_payload["status"] == "failed"

    # Publish preflight result preserves preflight_result=success and embeds python_acyclicity.
    (tmp_path / "run" / "pr-size-preflight.json").write_text(json.dumps({"preflight_result": "success"}), encoding="utf-8")
    (tmp_path / "run" / "file-size-advisory.json").write_text(json.dumps({"schema": "file-size-advisory/v1", "status": "ok"}), encoding="utf-8")
    pf_gh_out = tmp_path / "run" / "pf-gh-out"
    pf_gh_out.write_text("", encoding="utf-8")
    pf_proc = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", result_step["run"]],
        env={
            **os.environ,
            "RUNNER_TEMP": str(tmp_path / "run"),
            "GITHUB_OUTPUT": str(pf_gh_out),
            "SECRET_OUTCOME": "success",
            "SECRET_STATUS": "success",
            "SIZE_OUTCOME": "success",
            "SIZE_STATUS": "success",
            "SECURITY_OUTCOME": "success",
            "SECURITY_STATUS": "success",
        },
        capture_output=True, text=True, check=False,
    )
    assert pf_proc.returncode == 0, pf_proc.stderr
    pf_outputs = dict(line.split("=", 1) for line in pf_gh_out.read_text(encoding="utf-8").splitlines() if "=" in line)
    assert pf_outputs["preflight_result"] == "success"
    assert pf_outputs["preflight_reason"] == "none"

    # Quality step fails on failed/unavailable/corrupt, passes on skipped/ok.
    q_fail = subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", q_step["run"]],
        env={**os.environ, "PREFLIGHT_JSON_B64": pf_outputs["preflight_json_b64"]},
        capture_output=True, text=True, check=False,
    )
    assert q_fail.returncode == 1
    assert "PYTHON-ACYCLICITY-FAILED" in q_fail.stdout

    for status, expected_rc in (("skipped", 0), ("ok", 0), ("unavailable", 1), ("failed", 1)):
        encoded = base64.b64encode(json.dumps({
            "python_acyclicity": {"schema": "python-acyclicity/v1", "status": status, "reason": "test"},
        }).encode("utf-8")).decode("ascii")
        q_proc = subprocess.run(
            ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", q_step["run"]],
            env={**os.environ, "PREFLIGHT_JSON_B64": encoded},
            capture_output=True, text=True, check=False,
        )
        assert q_proc.returncode == expected_rc, (status, q_proc.stdout, q_proc.stderr)

    # Corrupt/missing python_acyclicity output in preflight result degrades to unavailable (never crashes preflight).
    for label, content in (
        ("missing", None),
        ("corrupt", "{bad"),
        ("wrong_schema", json.dumps({"schema": "other/v1", "status": "ok"})),
        ("bad_status", json.dumps({"schema": "python-acyclicity/v1", "status": "bogus"})),
        ("lone_surrogate", '{"schema":"python-acyclicity/v1","status":"failed","violations":[{"message":"\\udc80"}]}'),
    ):
        case_dir = tmp_path / f"pf-{label}"
        case_dir.mkdir()
        (case_dir / "pr-size-preflight.json").write_text(json.dumps({"preflight_result": "success"}), encoding="utf-8")
        if content is not None:
            (case_dir / "python-acyclicity.json").write_text(content, encoding="utf-8")
        gh_out = case_dir / "out"
        gh_out.write_text("", encoding="utf-8")
        res = subprocess.run(
            ["bash", "-euo", "pipefail", "-c", result_step["run"]],
            env={
                **os.environ, "RUNNER_TEMP": str(case_dir), "GITHUB_OUTPUT": str(gh_out),
                "SECRET_OUTCOME": "success", "SECRET_STATUS": "success",
                "SIZE_OUTCOME": "success", "SIZE_STATUS": "success",
                "SECURITY_OUTCOME": "success", "SECURITY_STATUS": "success",
            },
            capture_output=True, text=True, check=False,
        )
        assert res.returncode == 0, f"{label}: {res.stderr}"
        out = dict(line.split("=", 1) for line in gh_out.read_text(encoding="utf-8").splitlines() if "=" in line)
        assert out["preflight_result"] == "success"
        ledger = json.loads(base64.b64decode(out["preflight_json_b64"]).decode("utf-8"))
        assert ledger["python_acyclicity"]["status"] == "unavailable", label

    # caller-checks-outcome marks failure when python-acyclicity-lint fails.
    rec_out = tmp_path / "rec-out"
    rec_out.write_text("", encoding="utf-8")
    rec_proc = subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", record_step["run"]],
        env={
            **os.environ,
            "GITHUB_OUTPUT": str(rec_out),
            "PREFLIGHT_OUTCOME": "success",
            "PREFLIGHT_STATUS": "success",
            "RUN_QUALITY_OUTCOME": "success",
            "RUN_QUALITY_TERMINATION": "passed",
            "RUN_QUALITY_SIGNAL": "0",
            "RUN_QUALITY_EXIT_CODE": "0",
            "QUALITY_ENTRY_OUTCOME": "success",
            "RETENTION_LINT_OUTCOME": "success",
            "PYTHON_ACYCLICITY_OUTCOME": "failure",
        },
        capture_output=True, text=True, check=False,
    )
    assert rec_proc.returncode == 0, rec_proc.stderr
    assert "caller_checks=failed" in rec_out.read_text(encoding="utf-8").splitlines()
