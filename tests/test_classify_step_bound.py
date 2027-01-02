"""Behavioural lock for the classify step's HARD time boundaries (gate-hub#1547).

The step's only two external calls (`gh api`, then the classifier) used to carry
a soft upper limit only. GNU `timeout` sends SIGTERM at the limit and then waits
for the child for as long as it takes — forever, if the child ignores SIGTERM.
That is how `classify_pr_paths` once burned its whole 5-minute job budget: the
job was killed by GitHub, `review_expected` never reached the outputs, and the
aggregator read the empty output as an unexpected primary skip. `-k` turns that
into a bounded wait, and the bracketing `::notice::` lines make the next
occurrence locatable in the job log.

These tests execute the step's `run:` body EXTRACTED VERBATIM from the workflow
files, so the boundary under test is the one that ships — not a copy of it. To
avoid burning 60s of real wall-clock sleep per run, `_probe_step` interposes a
structure-preserving `timeout` wrapper ahead of the real GNU `timeout` binary:
it logs every raw `argv[1:]` to a sidecar JSONL file (bypassing `2>/dev/null` and
fail-open branches), scales only the declared numeric durations via `os.execv`
with `LC_ALL=C`, and never injects missing flags or exits early on drift. The
fakes below model the failure by ignoring SIGTERM outright; `exec sleep` keeps
the stub a single process so a SIGKILLed one leaves no orphan holding the
probe's pipes.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
# gate-shadow-v2.yml is a retired zero-slot shell; the hard boundary stays on
# Required Gate's own classify_pr_paths job.
WORKFLOWS = (
    REPO_ROOT / ".github" / "workflows" / "gate-v2.yml",
)
CLASSIFIER_REL = "_gate-classify-src/scripts/classify_pr_reviewable_paths.py"
REAL_CLASSIFIER = REPO_ROOT / "scripts" / "classify_pr_reviewable_paths.py"
JOB_BUDGET_SECONDS = 5 * 60  # the job's own `timeout-minutes: 5`

# The shipped boundary, as a contract. The behaviour tests below hold THIS
# expectation (not whatever the step's text happens to parse to), so deleting
# `-k` from the workflow turns the timing assertion red instead of quietly
# re-deriving a looser bound from the broken text; `test_both_external_calls_
# declare_a_hard_boundary` separately pins the workflow literal to it.
EXPECTED_BOUND = {"gh": (5, 30), "python3": (5, 20)}  # command -> (SIGKILL grace, limit)
# Scaled durations for the stubborn-child tests (~1.1s per call instead of 25-35s).
SCALED_BOUND = {"gh": (0.3, 0.8), "python3": (0.3, 0.8)}
SCALED_DURATION_MAP = {"5s": "0.3s", "30s": "0.8s", "20s": "0.8s"}
SCALED_HARD_CAP = 5.0
SCALED_MAX_ELAPSED = 4.0
MUTATION_HARD_CAP = 3.5

_BOUND = re.compile(r"timeout -k (\d+)s --foreground (\d+)s (gh|python3)\b")

_TIMEOUT_WRAPPER_TEMPLATE = '''#!{python}
import json
import os
import sys

LOG_PATH = {log_path!r}
REAL_TIMEOUT = {real_timeout!r}
SCALE_MAP = {scale_map!r}


def _rewrite(args):
    out = []
    i = 0
    saw_duration = False
    while i < len(args):
        arg = args[i]
        if saw_duration:
            out.append(arg)
            i += 1
            continue
        if arg == "--":
            out.append(arg)
            i += 1
            if i < len(args):
                out.append(SCALE_MAP.get(args[i], args[i]))
                i += 1
                saw_duration = True
            continue
        if arg in ("-k", "--kill-after", "-s", "--signal"):
            out.append(arg)
            i += 1
            if i < len(args):
                val = args[i]
                if arg in ("-k", "--kill-after"):
                    val = SCALE_MAP.get(val, val)
                out.append(val)
                i += 1
            continue
        if arg.startswith("--kill-after="):
            val = arg.split("=", 1)[1]
            out.append(f"--kill-after={{SCALE_MAP.get(val, val)}}")
            i += 1
            continue
        if arg.startswith("-k") and len(arg) > 2:
            val = arg[2:]
            out.append(f"-k{{SCALE_MAP.get(val, val)}}")
            i += 1
            continue
        if arg.startswith("--signal=") or (arg.startswith("-s") and len(arg) > 2):
            out.append(arg)
            i += 1
            continue
        if arg.startswith("-"):
            out.append(arg)
            i += 1
            continue
        out.append(SCALE_MAP.get(arg, arg))
        i += 1
        saw_duration = True
    return out


raw_args = sys.argv[1:]
with open(LOG_PATH, "a", encoding="utf-8") as fh:
    fh.write(json.dumps(raw_args) + "\\n")

rewritten = _rewrite(raw_args)
os.environ["LC_ALL"] = "C"
os.execv(REAL_TIMEOUT, [REAL_TIMEOUT, *rewritten])
'''

# gate-hub#1547's hang: answers nothing, not even SIGTERM.
_STUBBORN_GH = """#!/bin/bash
trap '' TERM
exec sleep 600
"""

_STUBBORN_CLASSIFIER = """#!/usr/bin/env python3
import signal
import time

signal.signal(signal.SIGTERM, signal.SIG_IGN)
time.sleep(600)
"""

# One changed path, in the fleet's default exempt set
# (scripts/classify_pr_reviewable_paths.py's FLEET_DEFAULT_EXEMPT).
_LEDGER_ONLY_LISTING = (
    '{"files": [{"filename": "retro/acceptance-log.jsonl"}], "truncated": false}\n'
)
_QUICK_GH = f"""#!/bin/bash
cat <<'JSON'
{_LEDGER_ONLY_LISTING}JSON
"""


@dataclass
class _Probe:
    elapsed: float
    finished: bool
    returncode: int | None
    stdout: str
    stderr: str
    github_output: str
    timeout_calls: list[list[str]]


def _classify_run(workflow: Path) -> str:
    raw = yaml.safe_load(workflow.read_text(encoding="utf-8"))
    step = next(
        s for s in raw["jobs"]["classify_pr_paths"]["steps"] if s.get("id") == "classify"
    )
    return step["run"]


def _bounds(run: str) -> dict[str, tuple[int, int]]:
    """The (grace, limit) each call's own `timeout -k` declares, per command."""
    return {cmd: (int(grace), int(limit)) for grace, limit, cmd in _BOUND.findall(run)}


def _write_exec(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


def _real_timeout_path(tmp_path: Path) -> str:
    found = shutil.which("timeout", path=os.environ.get("PATH"))
    assert found is not None, "GNU `timeout` not found on PATH"
    resolved = Path(found).resolve()
    tmp_resolved = tmp_path.resolve()
    assert resolved != tmp_resolved and tmp_resolved not in resolved.parents, (
        f"resolved `timeout` unexpectedly points into tmp_path: {resolved}"
    )
    return str(resolved)


def _probe_step(
    tmp_path: Path,
    run: str,
    *,
    gh_body: str,
    classifier_body: str,
    hard_cap: float,
    scale_durations: dict[str, str] | None = None,
    base_sha: str = "0" * 40,
    head_sha: str = "a" * 40,
) -> _Probe:
    """Run the extracted step body under `cwd=tmp_path`, with stubbed gh/classifier."""
    real_timeout = _real_timeout_path(tmp_path)
    assert " " not in sys.executable, f"unexpected space in sys.executable: {sys.executable!r}"
    bin_dir = tmp_path / "bin"
    call_log = tmp_path / "timeout_calls.jsonl"
    _write_exec(
        bin_dir / "timeout",
        _TIMEOUT_WRAPPER_TEMPLATE.format(
            python=sys.executable,
            log_path=str(call_log),
            real_timeout=real_timeout,
            scale_map=dict(scale_durations or {}),
        ),
    )
    _write_exec(bin_dir / "gh", gh_body)
    _write_exec(tmp_path / CLASSIFIER_REL, classifier_body)
    output = tmp_path / "github_output"
    output.write_text("", encoding="utf-8")
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "GITHUB_OUTPUT": str(output),
        "GH_TOKEN": "x",
        "REPOSITORY": "zlxlabs/gate",
        "BASE_SHA": base_sha,
        "HEAD_SHA": head_sha,
        "REVIEW_EXEMPT_PATHS": "",
    }
    started = time.monotonic()
    proc = subprocess.Popen(
        ["bash", "-c", run],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        # Own session so the whole group (bash → timeout → stub) can be killed
        # together when the cap trips; a wedged grandchild must not outlive it.
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=hard_cap)
        finished = True
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        stdout, stderr = proc.communicate()
        finished = False
    calls = (
        [json.loads(line) for line in call_log.read_text(encoding="utf-8").splitlines() if line]
        if call_log.exists()
        else []
    )
    return _Probe(
        elapsed=time.monotonic() - started,
        finished=finished,
        returncode=proc.returncode,
        stdout=stdout,
        stderr=stderr,
        github_output=output.read_text(encoding="utf-8"),
        timeout_calls=calls,
    )


def _assert_timeout_call(argv: list[str], command: str) -> None:
    grace, limit = _bound_for(command)
    expected_prefix = ["-k", f"{grace}s", "--foreground", f"{limit}s", command]
    assert argv[: len(expected_prefix)] == expected_prefix, (
        f"timeout argv drifted for {command}: expected prefix {expected_prefix!r}, got {argv!r}"
    )


def _bound_for(command: str) -> tuple[int, int]:
    assert command in EXPECTED_BOUND, f"no declared boundary for {command}"
    return EXPECTED_BOUND[command]


@pytest.mark.parametrize("workflow", WORKFLOWS, ids=lambda p: p.name)
def test_both_external_calls_declare_a_hard_boundary(workflow):
    bounds = _bounds(_classify_run(workflow))
    assert bounds == EXPECTED_BOUND, f"{workflow.name}: boundary drifted from the contract"
    for command, (grace, limit) in bounds.items():
        assert grace > 0, f"{workflow.name}: {command} declares no SIGKILL grace (-k {grace}s)"
    worst_case = sum(limit + grace for grace, limit in bounds.values())
    # 60s slack for checkout + job setup: the whole step must end far inside the
    # job budget, or the boundary has not actually bought the 5 minutes back.
    assert worst_case + 60 <= JOB_BUDGET_SECONDS, (
        f"{workflow.name}: boundary budget {worst_case}s + 60s slack exceeds "
        f"{JOB_BUDGET_SECONDS}s"
    )


def test_stubborn_gh_is_killed_and_the_step_stays_fail_open(tmp_path):
    run = _classify_run(WORKFLOWS[0])
    _grace, limit = SCALED_BOUND["gh"]
    probe = _probe_step(
        tmp_path,
        run,
        gh_body=_STUBBORN_GH,
        classifier_body=REAL_CLASSIFIER.read_text(encoding="utf-8"),
        hard_cap=SCALED_HARD_CAP,
        scale_durations=SCALED_DURATION_MAP,
    )
    assert probe.finished, (
        f"step never finished within {SCALED_HARD_CAP}s: the `gh` "
        "boundary does not hold a SIGTERM-ignoring child"
    )
    assert probe.elapsed >= limit, f"wrapper exited too fast ({probe.elapsed:.3f}s < {limit}s)"
    assert probe.elapsed <= SCALED_MAX_ELAPSED
    assert probe.returncode == 0, probe.stdout + probe.stderr
    assert "review_expected=true" in probe.github_output
    assert "review_expected=false" not in probe.github_output
    assert "listing PR files failed (exit=137)" in probe.stdout
    assert "step-start" in probe.stdout
    assert "step-end" in probe.stdout
    assert len(probe.timeout_calls) == 1
    _assert_timeout_call(probe.timeout_calls[0], "gh")


def test_stubborn_classifier_is_killed_and_the_step_stays_fail_open(tmp_path):
    run = _classify_run(WORKFLOWS[0])
    _grace, limit = SCALED_BOUND["python3"]
    probe = _probe_step(
        tmp_path,
        run,
        gh_body=_QUICK_GH,
        classifier_body=_STUBBORN_CLASSIFIER,
        hard_cap=SCALED_HARD_CAP,
        scale_durations=SCALED_DURATION_MAP,
    )
    assert probe.finished, (
        f"step never finished within {SCALED_HARD_CAP}s: the "
        "classifier boundary does not hold a SIGTERM-ignoring child"
    )
    assert probe.elapsed >= limit, f"wrapper exited too fast ({probe.elapsed:.3f}s < {limit}s)"
    assert probe.elapsed <= SCALED_MAX_ELAPSED
    assert probe.returncode == 0, probe.stdout + probe.stderr
    assert "review_expected=true" in probe.github_output
    assert "review_expected=false" not in probe.github_output
    assert "classifier failed" in probe.stdout
    assert "step-start" in probe.stdout
    assert "step-end" in probe.stdout
    assert len(probe.timeout_calls) == 2
    _assert_timeout_call(probe.timeout_calls[0], "gh")
    _assert_timeout_call(probe.timeout_calls[1], "python3")


def test_healthy_listing_still_classifies_to_false(tmp_path):
    """Control: with both stubs well-behaved the step's real output is unchanged."""
    run = _classify_run(WORKFLOWS[0])
    probe = _probe_step(
        tmp_path,
        run,
        gh_body=_QUICK_GH,
        classifier_body=REAL_CLASSIFIER.read_text(encoding="utf-8"),
        hard_cap=30,
    )
    assert probe.returncode == 0, probe.stdout + probe.stderr
    assert probe.github_output.splitlines() == ["review_expected=true", "review_expected=false"]
    assert "listing PR files failed" not in probe.stdout
    assert "classifier failed" not in probe.stdout
    assert "step-start" in probe.stdout
    assert "step-end" in probe.stdout
    assert len(probe.timeout_calls) == 2
    _assert_timeout_call(probe.timeout_calls[0], "gh")
    _assert_timeout_call(probe.timeout_calls[1], "python3")


def test_missing_kill_after_flag_hangs_until_hard_cap(tmp_path):
    """Negative mutation: dropping `-k 5s ` in memory must not be masked by wrapper."""
    run = _classify_run(WORKFLOWS[0])
    original = "timeout -k 5s --foreground 30s gh"
    assert original in run
    mutated = run.replace(original, "timeout --foreground 30s gh", 1)
    probe = _probe_step(
        tmp_path,
        mutated,
        gh_body=_STUBBORN_GH,
        classifier_body=REAL_CLASSIFIER.read_text(encoding="utf-8"),
        hard_cap=MUTATION_HARD_CAP,
        scale_durations=SCALED_DURATION_MAP,
    )
    assert probe.finished is False, (
        "removing `-k 5s ` unexpectedly finished instead of hanging a SIGTERM-ignoring child"
    )
    assert len(probe.timeout_calls) == 1
    assert "-k" not in probe.timeout_calls[0]


def test_drifted_timeout_args_fail_sidecar_contract(tmp_path):
    """Negative mutation: tampering `--foreground` or limit must fail sidecar assertion."""
    run = _classify_run(WORKFLOWS[0])
    mutations = (
        ("drop-foreground", "timeout -k 5s --foreground 30s gh", "timeout -k 5s 30s gh"),
        ("bump-limit", "timeout -k 5s --foreground 30s gh", "timeout -k 5s --foreground 60s gh"),
    )
    for label, target, replacement in mutations:
        assert target in run
        mutated = run.replace(target, replacement, 1)
        probe = _probe_step(
            tmp_path / label,
            mutated,
            gh_body=_QUICK_GH,
            classifier_body=REAL_CLASSIFIER.read_text(encoding="utf-8"),
            hard_cap=30,
        )
        assert probe.returncode == 0, probe.stdout + probe.stderr
        assert len(probe.timeout_calls) == 2
        with pytest.raises(AssertionError, match="timeout argv drifted for gh"):
            _assert_timeout_call(probe.timeout_calls[0], "gh")
