"""Contract + cross-boundary tests for gate-v2.yml's non-required ``reply_arbiter_shadow`` job.

#2649 step 9 (gate repo card B): the job runs the gate-hub author leg
``scripts/review/review-reply-author`` and the cross-family arbiter
``scripts/review/review-arbiter --author-replies`` over primary's canonical audit, then
archives ONE ``reply-arbiter-shadow/v1`` record to Silo d30. Shadow-only: nothing in the
required gate path depends on it.

What is locked here:

* the ``if`` predicate against real scenarios — the job starts only for the switch literal
  ``'1'``, a same-repo PR, and a primary that TERMINATED (success or failure: must_respond
  fails primary on purpose, and that red run is exactly what the shadow observes);
* ``reply_arbiter_shadow`` is absent from every other job's ``needs`` and from the
  gate/ledger conclusion path, so a red or skipped shadow job can neither redden nor green
  a PR, and it publishes no outputs for anyone to consume;
* per-PR concurrency in its own group, minimal read-only permissions inside the workflow
  ceiling, Silo credentials scoped to the upload step only;
* the two-leg budget arithmetic: each leg's ``REVIEW_GATE_TIMEOUT_S`` (900s) plus the
  5-minute finalize reserve equals the job timeout (35 min);
* the entry argv matches the real producers' CLIs (``tests/fixtures/reply_arbiter_shadow/
  leg_argv.json``, transcribed from gate-hub at a pinned commit) and the audit channel is
  byte-linked: primary's publish output → decode → both entries → record;
* the record script (``scripts/reply_arbiter_shadow.py``) routes ``missing_audit`` /
  ``head_mismatch`` / ``no_must_respond`` with zero model calls, joins the ok path against
  the real producer artifact shapes (fixtures transcribed from gate-hub's CLI-locked test
  shapes), derives the shared counters, records entry failures with a scrubbed stderr tail
  and always exits 0;
* the Silo key is the shared ``d30`` contract literal through the real
  ``scripts/silo_store.build_key``, and a failed record upload fails the job.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import subprocess
from pathlib import Path

import yaml

from scripts import silo_store

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "gate-v2.yml"
FIXTURES = REPO_ROOT / "tests" / "fixtures" / "reply_arbiter_shadow"
LEG_ARGV = json.loads((FIXTURES / "leg_argv.json").read_text(encoding="utf-8"))
AUDIT_SAMPLE = FIXTURES / "primary-audit-sample.json"
REPLIES_SAMPLE = FIXTURES / "author-replies-sample.json"
ARBITER_SAMPLE = FIXTURES / "arbiter-audit-sample.json"
JOB = "reply_arbiter_shadow"

GHA_VALUES = {
    "${{ github.repository_id }}": "1011924119",
    "${{ github.event.pull_request.number }}": "513",
    "${{ github.event.pull_request.head.sha }}": "c" * 40,
    "${{ github.run_id }}": "38216552886",
    "${{ github.run_attempt }}": "1",
    "${{ runner.temp }}": "/runner/_temp",
    "${{ github.workspace }}": "/workspace",
    "${{ github.repository }}": "zlxlabs/gate",
}

def _raw() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _job() -> dict:
    return _raw()["jobs"][JOB]


def _step(job: dict, name: str) -> dict:
    return next(step for step in job["steps"] if step.get("name") == name)


def _joined(run: str) -> list[str]:
    """Run-block lines with shell line continuations folded away."""
    return re.sub(r"\\\n\s*", " ", run).splitlines()


def _substitute(value: str) -> str:
    for expression, literal in GHA_VALUES.items():
        value = value.replace(expression, literal)
    assert "${{" not in value, value
    return value


def _bash(run: str, env: dict[str, str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", "-euo", "pipefail", "-c", run],
        cwd=cwd, env={**os.environ, **env}, capture_output=True, text=True, timeout=120,
    )


def _sparse_scripts(tmp_path: Path) -> None:
    """Mirror the job's sparse checkout layout: _gate-silo-src/scripts -> this repo's scripts."""
    target = tmp_path / "_gate-silo-src" / "scripts"
    if target.is_symlink():
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    target.symlink_to(REPO_ROOT / "scripts")


def _run_preflight(tmp_path: Path, audit_bytes: bytes | None, head: str) -> tuple[subprocess.CompletedProcess, dict[str, str]]:
    """The real decode+preflight step against primary's real publish payload shape."""
    import base64
    import gzip

    _sparse_scripts(tmp_path)
    decode = _step(_job(), "Decode canonical primary audit and preflight")
    audit_path = tmp_path / "reply-arbiter-shadow" / "primary-review-audit.json"
    payload = "" if audit_bytes is None else base64.b64encode(gzip.compress(audit_bytes, 9)).decode("ascii")
    output = tmp_path / "github_output"
    output.write_text("", encoding="utf-8")
    env = {
        "AUDIT_PAYLOAD_GZ_B64": payload,
        "AUDIT_PATH": str(audit_path),
        "CHECKOUT_HEAD": head,
        "PREFLIGHT_OUT": str(tmp_path / "reply-arbiter-shadow" / "preflight.env"),
        "GITHUB_OUTPUT": str(output),
    }
    result = _bash(_substitute(decode["run"]), env, tmp_path)
    pairs = dict(
        line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines() if "=" in line
    )
    return result, pairs


# ── if: predicate ───────────────────────────────────────────────────────────


def _comparison(operand: str, context: dict) -> bool:
    match = re.fullmatch(
        r"\s*([A-Za-z0-9_.]+)\s*(==|!=)\s*(?:'([^']*)'|([A-Za-z0-9_.]+))\s*", operand
    )
    assert match, f"unsupported shadow if operand: {operand!r}"
    left, operator, literal, right_path = match.groups()

    def resolve(path: str):
        value = context
        for part in path.split("."):
            if not isinstance(value, dict) or part not in value:
                return None
            value = value[part]
        return value

    actual = resolve(left)
    expected = literal if right_path is None else resolve(right_path)
    return (operator == "==") == (actual == expected)


def _evaluate(condition: str, context: dict, *, expected_disjunctions: int = 0) -> bool:
    """Evaluate the job's ``if``: a conjunction whose primary-result conjunct is a two-state
    disjunction (success|failure) — the must_respond red-primary scenario must start the job."""
    body = condition.strip()
    assert body.startswith("${{") and body.endswith("}}"), condition
    expression = body[3:-2].strip()
    disjunctions = 0
    for conjunct in _split_top_level(expression, "&&"):
        conjunct = conjunct.strip()
        if conjunct in ("always()", "!cancelled()"):
            continue
        if conjunct.startswith("(") and conjunct.endswith(")"):
            alternatives = _split_top_level(conjunct[1:-1], "||")
            assert len(alternatives) == 2, alternatives
            disjunctions += 1
            if not any(_comparison(part, context) for part in alternatives):
                return False
        elif not _comparison(conjunct, context):
            return False
    assert disjunctions == expected_disjunctions, (
        "exactly the primary-result conjunct may be a disjunction")
    return True


def _split_top_level(expression: str, operator: str) -> list[str]:
    parts, depth, current = [], 0, []
    index = 0
    while index < len(expression):
        chunk = expression[index:]
        if chunk.startswith(operator) and depth == 0:
            parts.append("".join(current))
            current = []
            index += len(operator)
            continue
        character = expression[index]
        depth += (character == "(") - (character == ")")
        current.append(character)
        index += 1
    parts.append("".join(current))
    return parts


def _context(**overrides) -> dict:
    context = {
        "needs": {"primary": {"result": "success"}},
        "vars": {"REPLY_ARBITER_SHADOW": "1"},
        "github": {
            "repository": "zlxlabs/gate",
            "event": {"pull_request": {"head": {"repo": {"full_name": "zlxlabs/gate"}}}},
        },
    }
    for path, value in overrides.items():
        node = context
        parts = path.split(".")
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        if value is None:
            node.pop(parts[-1], None)
        else:
            node[parts[-1]] = value
    return context


def test_reply_arbiter_shadow_runs_only_when_switch_is_the_literal_1_primary_terminated_and_same_repo():
    condition = _job()["if"]
    # A job-level ``if`` without a status function gets an implicit ``success()`` prefix,
    # which would make the primary-failure branch unreachable (gate#516
    # correctness.shadow-job-failure-condition): the expression must START with one.
    assert condition.startswith("${{ !cancelled() &&") or condition.startswith("${{ always() &&"), condition
    assert _evaluate(condition, _context(), expected_disjunctions=1) is True
    # The core observation scenario: must_respond fails primary on purpose and the audit is
    # still published — the shadow must start on a RED primary.
    assert _evaluate(condition, _context(**{"needs.primary.result": "failure"}), expected_disjunctions=1) is True
    scenarios = {
        "primary cancelled": {"needs.primary.result": "cancelled"},
        "primary skipped": {"needs.primary.result": "skipped"},
        "switch is the literal 0": {"vars.REPLY_ARBITER_SHADOW": "0"},
        "switch is another truthy-looking value": {"vars.REPLY_ARBITER_SHADOW": "true"},
        "switch missing": {"vars.REPLY_ARBITER_SHADOW": None},
        "fork pull request": {
            "github.event.pull_request.head.repo.full_name": "attacker/gate",
        },
    }
    for label, overrides in scenarios.items():
        assert _evaluate(condition, _context(**overrides), expected_disjunctions=1) is False, label


# ── aggregation independence ────────────────────────────────────────────────


def test_reply_arbiter_shadow_is_not_part_of_the_gate_aggregation_and_publishes_no_outputs():
    raw = _raw()
    assert raw["jobs"][JOB]["needs"] == ["primary"]
    assert raw["jobs"][JOB].get("outputs") is None
    for name, job in raw["jobs"].items():
        if name == JOB:
            continue
        needs = job.get("needs") or []
        needs = [needs] if isinstance(needs, str) else list(needs)
        assert JOB not in needs, name
    assert raw["jobs"]["gate"]["needs"] == ["quality", "primary", "classify_pr_paths", "reply_arbiter_enforce"]
    assert raw["jobs"]["ledger"]["needs"] == ["quality", "primary", "gate", "classify_pr_paths"]
    assert raw["jobs"]["sol_async_publish"]["needs"] == ["sol_async"]
    for name in ("gate", "ledger", "quality", "primary", "sol_async", "sol_async_publish"):
        assert JOB not in yaml.safe_dump(raw["jobs"][name], allow_unicode=True), name
    # Failures stay visible (no job-level continue-on-error) but nothing can require this job.
    assert raw["jobs"][JOB].get("continue-on-error") is None


def test_reply_arbiter_shadow_concurrency_cancels_stale_runs_per_pr_in_its_own_group():
    raw = _raw()
    concurrency = raw["jobs"][JOB]["concurrency"]
    assert concurrency["cancel-in-progress"] is True
    group = concurrency["group"]
    assert "github.event.pull_request.number" in group
    assert "reply-arbiter-shadow" in group
    other_groups = {
        name: job["concurrency"]["group"]
        for name, job in raw["jobs"].items()
        if name != JOB and "concurrency" in job
    }
    assert group not in other_groups.values(), other_groups


# ── budget / permissions / credentials ──────────────────────────────────────


def test_reply_arbiter_shadow_budget_locks_author_leg_plus_arbiter_leg_plus_reserve():
    job = _job()
    legs = _step(job, "Run reply author and arbiter legs")
    timeout = job["timeout-minutes"]
    assert type(timeout) is int
    leg_budget_s = int(legs["env"]["REVIEW_GATE_TIMEOUT_S"])
    assert leg_budget_s > 0
    # Two sequential legs, each internally bounded by REVIEW_GATE_TIMEOUT_S, plus the
    # 5-minute finalize reserve — the arithmetic is the lock, not the literals.
    assert timeout == (leg_budget_s * 2) // 60 + 5
    assert timeout == 35


def test_reply_arbiter_shadow_permissions_are_minimal_and_inside_the_workflow_ceiling():
    raw = _raw()
    ceiling = raw["permissions"]
    declared = raw["jobs"][JOB]["permissions"]
    assert declared == {"actions": "read", "contents": "read", "pull-requests": "read"}
    assert all(level == "read" for level in declared.values())
    for scope, level in declared.items():
        assert ceiling.get(scope) == "write" or level == "read", scope
    # Silo/AWS credentials are scoped to the upload step only; the model legs never see them.
    offenders = sorted(
        (step.get("name"), key)
        for step in raw["jobs"][JOB]["steps"]
        if step.get("name") != "Upload reply arbiter shadow record"
        for key in (step.get("env") or {})
        if re.match(r"^(GITHUB_TOKEN|SILO_|AWS_)", key)
    )
    assert offenders == [], offenders
    legs = _step(raw["jobs"][JOB], "Run reply author and arbiter legs")
    assert legs["run"].count("secrets.") == 0 and "github.token" not in legs["run"]


# ── producer argv / artifact channel (cross-repo contract) ──────────────────


def test_reply_arbiter_shadow_leg_argv_matches_the_gate_hub_producer_clis():
    job = _job()
    legs = _step(job, "Run reply author and arbiter legs")
    author_spec = LEG_ARGV["author_leg"]
    arbiter_spec = LEG_ARGV["arbiter_leg"]
    invocations = [
        line for line in _joined(legs["run"])
        if re.search(r"(review-reply-author|review-arbiter)", line) and "--primary-audit" in line
    ]
    assert len(invocations) == 2, invocations
    author_line, arbiter_line = invocations
    assert author_spec["script"] in author_line and arbiter_spec["script"] in arbiter_line
    for line, spec in ((author_line, author_spec), (arbiter_line, arbiter_spec)):
        assert re.search(r"python3\s+\"\$\{GATE_HUB_DIR:-/opt/gate-hub\}", line), line
        flags = re.findall(r"--[a-z-]+", line)
        assert len(flags) == len(set(flags)), flags
        assert sorted(flags) == sorted(spec["options"]), flags
        for option, option_spec in spec["options"].items():
            if option_spec["required"]:
                assert option in flags, option
    # The reply file the arbiter consumes is exactly the artifact the author leg wrote.
    assert "--author-replies" in arbiter_line
    author_out = shlex.split(author_line)[shlex.split(author_line).index("--out") + 1]
    arbiter_replies = shlex.split(arbiter_line)[shlex.split(arbiter_line).index("--author-replies") + 1]
    assert author_out == arbiter_replies
    # The shadow job has no history resolver, so it degrades to 0 out loud instead of
    # baking the zero into the invocation (gate-hub#3057).
    prior = shlex.split(arbiter_line)[shlex.split(arbiter_line).index("--prior-rounds") + 1]
    assert prior == "$PRIOR_ROUNDS"
    assert "PRIOR_ROUNDS=0" in legs["run"]
    assert "GATE-ARBITER-PRIOR-ROUNDS-DEGRADED: source=reply-arbiter-shadow" in legs["run"]
    # resolve_review_diff_scope hard-requires an explicit run mode (missing → ReviewScopeError);
    # both entries run PAYLOAD_ONLY exactly like review-primary's own step.
    assert legs["env"]["REVIEW_RUN_MODE"] == "PAYLOAD_ONLY"
    # Both entries' combined output is redirected into files — model output never reaches
    # the public log, and only the record step reads those files back.
    assert re.search(r">\"\$AUTHOR_STDERR\" 2>&1", legs["run"])
    assert re.search(r">\"\$ARBITER_STDERR\" 2>&1", legs["run"])
    record = _step(job, "Build reply arbiter shadow record")
    assert record["env"]["AUTHOR_STDERR"] == "${{ steps.shadow_legs.outputs.author_stderr }}"
    assert record["env"]["ARBITER_STDERR"] == "${{ steps.shadow_legs.outputs.arbiter_stderr }}"
    assert "cat" not in legs["run"]
    # Scope-prepare failure attribution (gate#516 reliability.shadow_scope_failure_unrecorded):
    # the materialize step writes its failure code and the record step overrides the status
    # with it; the upload keeps its always() condition so the failed record still ships.
    scope = _step(job, "Materialize review scope commits")
    assert scope["id"] == "shadow_scope"
    assert 'echo "scope_status=scope_prepare_failed" >> "$GITHUB_OUTPUT"' in scope["run"]
    assert 'exit 1' in scope["run"]
    assert record["env"]["SCOPE_STATUS"] == "${{ steps.shadow_scope.outputs.scope_status }}"
    upload = _step(job, "Upload reply arbiter shadow record")
    assert upload["if"] == "always() && steps.shadow_preflight.outputs.status != ''"


def test_reply_arbiter_shadow_audit_channel_is_byte_linked_end_to_end():
    job = _job()
    decode = _step(job, "Decode canonical primary audit and preflight")
    legs = _step(job, "Run reply author and arbiter legs")
    record = _step(job, "Build reply arbiter shadow record")
    assert decode["env"]["AUDIT_PAYLOAD_GZ_B64"] == "${{ needs.primary.outputs.audit_json_gz_b64 }}"
    assert decode["id"] == "shadow_preflight"
    assert legs["env"]["AUDIT_PATH"] == decode["env"]["AUDIT_PATH"]
    assert record["env"]["AUDIT_PATH"] == decode["env"]["AUDIT_PATH"]
    assert record["env"]["AUDIT_ATTEMPT"] == "${{ needs.primary.outputs.audit_attempt }}"
    assert record["env"]["PREFLIGHT_STATUS"] == "${{ steps.shadow_preflight.outputs.status }}"
    assert record["env"]["REPLIES_PATH"] == "${{ steps.shadow_legs.outputs.replies_path }}"
    assert record["env"]["ARBITER_PATH"] == "${{ steps.shadow_legs.outputs.arbiter_path }}"
    assert record["env"]["RECORD_PATH"].endswith("reply-arbiter-shadow-record.json")
    assert "--summary-path" in record["run"]
    # Zero-model-call routing: the legs and their scope materialization are gated on the
    # preflight status, and the record still runs when the legs did not.
    for step in (legs, _step(job, "Materialize review scope commits")):
        assert step["if"] == "steps.shadow_preflight.outputs.status == 'ok'", step["name"]
    assert record["if"] == "always() && steps.shadow_preflight.outputs.status != ''"
    names = [step.get("name") for step in job["steps"]]
    assert names.index("Decode canonical primary audit and preflight") < names.index(
        "Materialize review scope commits") < names.index("Run reply author and arbiter legs") < names.index("Build reply arbiter shadow record")
    tools = _step(job, "Checkout gate tools for reply arbiter shadow")
    for script in ("scripts/reply_arbiter_shadow.py", "scripts/scrub_outbound.py",
                   "scripts/gate_source.py", "scripts/silo_store.py", "scripts/silo_exec.sh"):
        assert script in tools["env"]["GATE_CHECKOUT_SPARSE"], script


# ── preflight routing (real decode step against real payload shapes) ────────


def test_preflight_decodes_primary_payload_and_routes_the_four_terminal_states(tmp_path):
    audit_bytes = AUDIT_SAMPLE.read_bytes()
    import base64
    import gzip

    def payload(raw: bytes) -> str:
        return base64.b64encode(gzip.compress(raw, 9)).decode("ascii")

    head = json.loads(audit_bytes)["head_sha"]
    result, pairs = _run_preflight(tmp_path, audit_bytes, head)
    assert result.returncode == 0, result.stderr
    assert pairs == {
        "status": "ok", "must_respond": "2", "audit_sha256": hashlib.sha256(audit_bytes).hexdigest(),
        "head": head, "base": json.loads(audit_bytes)["base_sha"],
        "merge_base": json.loads(audit_bytes)["merge_base_sha"],
    }
    assert "REPLY-ARBITER-SHADOW-PREFLIGHT status=ok" in result.stdout

    result, pairs = _run_preflight(tmp_path, None, head)  # primary published no payload
    assert result.returncode == 0, result.stderr
    assert pairs["status"] == "missing_audit" and pairs["must_respond"] == "0"

    result, pairs = _run_preflight(tmp_path, b"{not json", head)  # undecodable audit
    assert result.returncode == 0, result.stderr
    assert pairs["status"] == "missing_audit"

    result, pairs = _run_preflight(tmp_path, audit_bytes, "d" * 40)  # checkout moved on
    assert result.returncode == 0, result.stderr
    assert pairs["status"] == "head_mismatch" and pairs["must_respond"] == "2"

    no_must_respond = json.loads(audit_bytes)
    for finding in no_must_respond["result"]["findings"]:
        finding["gate_action"] = "comment"
    result, pairs = _run_preflight(tmp_path, json.dumps(no_must_respond).encode(), head)
    assert result.returncode == 0, result.stderr
    assert pairs["status"] == "no_must_respond" and pairs["must_respond"] == "0"


# ── record script: real producer artifact shapes ────────────────────────────


def _run_record(tmp_path, *, status="ok", head=None, audit_path=None, replies=None,
                arbiter=None, author_exit="0", arbiter_exit="0", author_stderr=None,
                arbiter_stderr=None, audit_attempt="7", runtime_env=None,
                out=None) -> tuple[int, dict, str]:
    script = REPO_ROOT / "scripts" / "reply_arbiter_shadow.py"
    record_path = Path(out) if out is not None else tmp_path / "reply-arbiter-shadow-record.json"
    summary_path = tmp_path / "job-summary.md"
    audit = audit_path if audit_path is not None else AUDIT_SAMPLE
    argv = [
        "record", "--out", str(record_path), "--audit", str(audit),
        "--audit-attempt", audit_attempt, "--head", head or json.loads(AUDIT_SAMPLE.read_bytes())["head_sha"],
        "--repository", "zlxlabs/gate", "--pr", "513", "--run-id", "38216552886",
        "--run-attempt", "1", "--status", status,
        "--author-exit", author_exit, "--arbiter-exit", arbiter_exit,
        "--summary-path", str(summary_path),
    ]
    if replies is not None:
        argv += ["--replies", str(replies)]
    if arbiter is not None:
        argv += ["--arbiter", str(arbiter)]
    if author_stderr is not None:
        argv += ["--author-stderr", str(author_stderr)]
    if arbiter_stderr is not None:
        argv += ["--arbiter-stderr", str(arbiter_stderr)]
    result = subprocess.run(
        ["python3", str(script), *argv], capture_output=True, text=True, timeout=60,
        env={**os.environ, **(runtime_env or {})})
    record = json.loads(record_path.read_text(encoding="utf-8")) if record_path.exists() else None
    summary = summary_path.read_text(encoding="utf-8") if summary_path.exists() else ""
    return result.returncode, record, summary


def test_record_ok_path_joins_the_real_producer_shapes_and_counts_the_shared_buckets(tmp_path):
    rc, record, summary = _run_record(
        tmp_path, replies=REPLIES_SAMPLE, arbiter=ARBITER_SAMPLE)
    assert rc == 0, record
    audit = json.loads(AUDIT_SAMPLE.read_bytes())
    replies = json.loads(REPLIES_SAMPLE.read_bytes())
    arbiter = json.loads(ARBITER_SAMPLE.read_bytes())
    assert record["schema"] == "reply-arbiter-shadow/v1"
    assert record["reason"] == "ok"
    assert record["audit"] == {
        "source_attempt": "7",
        "sha256": hashlib.sha256(AUDIT_SAMPLE.read_bytes()).hexdigest(),
        "bytes": AUDIT_SAMPLE.stat().st_size,
    }
    assert record["must_respond_ids"] == ["correctness.data-loss", "correctness.unannotated"]
    assert record["counts"] == {
        "must_respond": 2, "concede": 1, "rebut": 1, "unavailable": 0,
        "released": 1, "uphold": 0, "undetermined": 1,
    }
    released, conceded = record["entries"]
    assert released["finding_id"] == "correctness.data-loss"
    assert released["author_decision"] == "rebut"
    assert released["arbiter_decision"] == "overturn"
    assert released["producer_family"] == "openai" and released["arbiter_family"] == "deepseek"
    assert released["unavailable_reason"] is None
    # The digest is the producer's own recorded value (gate-hub reply_digest semantics).
    assert released["author_reply_digest"] == arbiter["decisions"][0]["author_reply_digest"]
    assert conceded["author_decision"] == "concede"
    assert conceded["arbiter_decision"] == "undetermined"
    assert conceded["unavailable_reason"] == "author_reply_conceded"
    assert conceded["author_reply_digest"] == arbiter["decisions"][1]["author_reply_digest"]
    assert record["entry_failures"] == {}
    assert record["arbiter_unavailable_reason"] is None
    # primary_audit_digest of the real producer equals this repo's own audit byte digest.
    assert arbiter["primary_audit_digest"] == record["audit"]["sha256"]
    # Summary carries counts and job-level reason codes ONLY: no reply prose, no citations,
    # no per-finding reasons or model text (those live in the Silo record only).
    assert f"reason=ok must_respond=2 concede=1 rebut=1 unavailable=0 released=1 uphold=0 undetermined=1" in summary
    for leak in ("确实有问题", "VALUE = 2", "核查输出证明", "author_reply_conceded"):
        assert leak not in summary, leak
    # Identity comes from the job (real repository/PR), not from the fixture audit.
    assert record["repository"] == "zlxlabs/gate" and record["pr"] == 513
    assert record["head_sha"] == audit["head_sha"] and record["run_id"] == "38216552886"


def test_record_digest_falls_back_to_the_producer_rule_when_the_arbiter_never_ran(tmp_path):
    """author_reply_digest without an arbiter decision uses the same canonical-JSON sha256
    rule gate-hub's review.arbiter_replies.reply_digest defines (documented equivalence);
    the run lands as entry_failed and a STALE arbiter artifact at the same path is never
    joined (non-zero exit contributes nothing)."""
    stale_arbiter = tmp_path / "arbiter-audit.json"
    stale_arbiter.write_text("{\"schema\": \"arbiter-audit/v1\", \"stale\": true}", encoding="utf-8")
    rc, record, _summary = _run_record(
        tmp_path, replies=REPLIES_SAMPLE, arbiter=stale_arbiter,
        arbiter_exit="2", author_stderr=None,
        arbiter_stderr=None)
    assert rc == 0
    assert record["reason"] == "entry_failed"
    assert record["counts"]["rebut"] == 1 and record["counts"]["released"] == 0
    assert record["entry_failures"]["arbiter"]["code"] == "arbiter_entry_failed"
    assert record["entry_failures"]["arbiter"]["exit"] == 2
    rebut = json.loads(REPLIES_SAMPLE.read_bytes())["replies"][0]
    canonical = json.dumps(rebut, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    expected = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    assert record["entries"][0]["author_reply_digest"] == expected
    assert record["entries"][0]["arbiter_decision"] is None
    assert record["entries"][0]["producer_family"] is None


def test_record_routes_terminal_states_with_zero_entries_and_exit_zero(tmp_path):
    broken = tmp_path / "primary-audit.json"
    broken.write_bytes(b"{not json")
    rc, record, summary = _run_record(tmp_path, status="missing_audit", audit_path=broken)
    assert rc == 0
    assert record["reason"] == "missing_audit"
    assert record["audit"]["sha256"] is None and record["audit"]["source_attempt"] == "7"
    assert record["entries"] == [] and record["must_respond_ids"] == []
    assert set(record["counts"].values()) == {0}
    assert "reason=missing_audit" in summary

    rc, record, _ = _run_record(tmp_path, status="head_mismatch", head="d" * 40)
    assert rc == 0
    assert record["reason"] == "head_mismatch"
    assert record["entries"] == [] and record["counts"]["must_respond"] == 2
    assert record["must_respond_ids"] == ["correctness.data-loss", "correctness.unannotated"]

    comment_only = json.loads(AUDIT_SAMPLE.read_bytes())
    for finding in comment_only["result"]["findings"]:
        finding["gate_action"] = "comment"
    (tmp_path / "comment-only.json").write_text(json.dumps(comment_only), encoding="utf-8")
    rc, record, _ = _run_record(tmp_path, status="no_must_respond", audit_path=tmp_path / "comment-only.json")
    assert rc == 0
    assert record["reason"] == "no_must_respond"
    assert record["counts"]["must_respond"] == 0 and record["entries"] == []


def test_record_no_must_respond_writes_when_out_parent_is_missing(tmp_path):
    """no_must_respond skips the model-leg mkdir of out/; record must create that parent.

    gate-hub run 47788027726 (job reply_arbiter_shadow) died with FileNotFoundError
    writing the .tmp under a directory that only the skipped leg step created.
    """
    out = tmp_path / "reply-arbiter-shadow" / "out" / "reply-arbiter-shadow-record.json"
    assert not out.parent.exists()
    rc, record, _summary = _run_record(tmp_path, status="no_must_respond", out=out)
    assert rc == 0
    assert out.is_file()
    assert record["reason"] == "no_must_respond"
    assert not out.with_name(out.name + ".tmp").exists()


def test_record_entry_failures_capture_exit_codes_and_scrubbed_stderr_tails(tmp_path):
    stderr = tmp_path / "author-stderr.log"
    # Sensitive values sit inside the LAST STDERR_TAIL_BYTES bytes of the real stream:
    # scrub_outbound's static pattern shapes (AUTH_PATH, ABSOLUTE_PATH) plus the runner-local
    # RUNNER_TEMP value picked up from the environment.
    stderr.write_text(
        "x" * 4000 + "\nreply-author failed\nauth dir /opt/review-auth/deepseek.env missing\n"
        "trace at /runner/_work/repo/repo/step.py\n"
        "artifact dropped /runner/_temp/reply-arbiter-shadow/author-stderr.log\n",
        encoding="utf-8",
    )
    # A STALE artifact left at the out path by an earlier write is never joined: the run is
    # entry_failed with the real rc (gate#516 correctness.shadow-entry-exit-status).
    stale_replies = tmp_path / "author-replies.json"
    stale_replies.write_text("{\"schema\": \"author-replies/v1\", \"stale\": true}", encoding="utf-8")
    rc, record, summary = _run_record(
        tmp_path, replies=stale_replies, author_exit="3",
        author_stderr=stderr, runtime_env={"RUNNER_TEMP": "/runner/_temp"})
    assert rc == 0  # entry failure never fails the shadow job
    assert record["reason"] == "entry_failed"
    failure = record["entry_failures"]["author"]
    assert failure["code"] == "author_entry_failed" and failure["exit"] == 3
    assert record["entries"][0]["author_decision"] is None  # stale artifact not joined
    assert record["counts"]["concede"] == 0 and record["counts"]["rebut"] == 0
    assert record["counts"]["must_respond"] == 2  # the audit's must_respond set is still counted
    tail = failure["stderr_tail"]
    assert len(tail.encode("utf-8")) <= 4096 + 100  # tail budget (plus redaction markers)
    assert "/opt/review-auth" not in tail and "/runner/_work" not in tail
    assert "/runner/_temp" not in tail and "[REDACTED:" in tail
    assert "author:author_entry_failed" in summary and "reason=entry_failed" in summary
    # exit 0 without the promised artifact is its own typed failure, not a silent ok.
    rc, record, _ = _run_record(
        tmp_path, replies=tmp_path / "still-absent.json", author_exit="0")
    assert rc == 0
    assert record["entry_failures"]["author"] == {
        "code": "author_artifact_missing", "exit": 0}
    assert record["reason"] == "entry_failed"
    assert record["counts"]["must_respond"] == 2  # the audit's must_respond set is still counted
    assert record["entries"][0]["author_decision"] is None


def test_record_scope_prepare_failure_lands_as_a_failed_record_with_audit_counts(tmp_path):
    """gate#516 reliability.shadow_scope_failure_unrecorded: a scope-prepare failure overrides
    the ok preflight status — failed record with the audit's counts, never ok, exit 0."""
    rc, record, summary = _run_record(tmp_path, status="scope_prepare_failed")
    assert rc == 0
    assert record["reason"] == "scope_prepare_failed"
    assert record["entries"] == []
    assert record["counts"]["must_respond"] == 2
    assert record["must_respond_ids"] == ["correctness.data-loss", "correctness.unannotated"]
    assert record["audit"]["sha256"] == hashlib.sha256(AUDIT_SAMPLE.read_bytes()).hexdigest()
    assert "reason=scope_prepare_failed" in summary


# ── Silo key (shared contract) ──────────────────────────────────────────────


def test_reply_arbiter_shadow_record_key_matches_the_shared_d30_contract():
    job = _job()
    upload = _step(job, "Upload reply arbiter shadow record")
    record_step = _step(job, "Build reply arbiter shadow record")
    assert upload["env"]["ARTIFACT_NAME"] == (
        "reply-arbiter-shadow-v1-${{ github.repository_id }}-${{ github.event.pull_request.number }}"
        "-${{ github.event.pull_request.head.sha }}-${{ github.run_id }}-${{ github.run_attempt }}"
    )
    assert upload["continue-on-error"] is True
    assert upload["env"]["RECORD_PATH"] == record_step["env"]["RECORD_PATH"]
    invocation = next(line for line in _joined(upload["run"]) if " put " in line)
    tokens = shlex.split(invocation)
    assert tokens[1] == "put"
    options = dict(zip(tokens[2::2], tokens[3::2]))
    assert options["--tier"] == "d30"

    def env_value(option: str) -> str:
        return _substitute(upload["env"][options[option].strip("$")])

    key = silo_store.build_key(options["--tier"], env_value("--repo-id"), env_value("--name"),
                               Path(env_value("--file")).name)
    assert key == (
        "d30/1011924119/reply-arbiter-shadow-v1-1011924119-513-" + "c" * 40
        + "-38216552886-1/reply-arbiter-shadow-record.json"
    )


def test_reply_arbiter_shadow_upload_failure_fails_the_job_with_the_real_key(tmp_path):
    upload = _step(_job(), "Upload reply arbiter shadow record")
    fail = _step(_job(), "Fail reply arbiter shadow when record upload failed")
    assert "always()" in fail["if"]
    for outcome, expected in (("failure", True), ("success", False), ("skipped", False)):
        assert _evaluate(fail["if"], {"steps": {upload["id"]: {"outcome": outcome}}}) is expected
    assert fail["env"]["ARTIFACT_NAME"] == upload["env"]["ARTIFACT_NAME"]
    artifact = _substitute(fail["env"]["ARTIFACT_NAME"])
    env = {key: _substitute(value) for key, value in fail["env"].items()}
    result = _bash(fail["run"], env, tmp_path)
    assert result.returncode != 0
    assert result.stdout.strip() == (
        "::error::REPLY-ARBITER-SHADOW-RECORD-UPLOAD-FAILED key=d30/1011924119/"
        + artifact + "/reply-arbiter-shadow-record.json"
    )


# ── leg step behavior (real run block, stub entries) ─────────────────────


def _stub_gate_hub(tmp_path: Path, *, author_exit: int, arbiter_canary: Path | None = None) -> Path:
    """A fake gate-hub whose entries write their promised artifact then exit as told."""
    hub = tmp_path / "stub-gate-hub"
    scripts = hub / "scripts" / "review"
    scripts.mkdir(parents=True)
    (scripts / "review-reply-author").write_text(
        "import sys\n"
        "args = sys.argv\n"
        "out = args[args.index('--out') + 1]\n"
        "with open(out, 'w', encoding='utf-8') as handle:\n"
        "    handle.write('{\"schema\": \"author-replies/v1\", \"head\": \"\" }')\n"
        f"sys.exit({author_exit})\n",
        encoding="utf-8",
    )
    (scripts / "review-arbiter").write_text(
        (f"open('{arbiter_canary}', 'w').close()\n" if arbiter_canary else "")
        + "import sys\n"
        "args = sys.argv\n"
        "out = args[args.index('--out') + 1]\n"
        "with open(out, 'w', encoding='utf-8') as handle:\n"
        "    handle.write('{\"schema\": \"arbiter-audit/v1\"}')\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    return hub


def test_legs_step_captures_real_exit_codes_and_never_trusts_stale_artifacts(tmp_path):
    """gate#516 correctness.shadow-entry-exit-status: `if ! cmd; then rc=$?` records the
    NEGATED status (0), not the real one. The step must publish the real exit code and
    remove the artifact a failed entry may have left at the out path."""
    legs = _step(_job(), "Run reply author and arbiter legs")
    stub = _stub_gate_hub(tmp_path, author_exit=3)
    out_dir = tmp_path / "out"
    github_output = tmp_path / "github_output"
    github_output.write_text("", encoding="utf-8")
    env = {
        "GATE_HUB_DIR": str(stub),
        "AUDIT_PATH": str(tmp_path / "audit.json"),
        "OUT_DIR": str(out_dir),
        "AUTHOR_STDERR": str(tmp_path / "author-stderr.log"),
        "ARBITER_STDERR": str(tmp_path / "arbiter-stderr.log"),
        "GITHUB_OUTPUT": str(github_output),
    }
    result = _bash(legs["run"], env, tmp_path)
    assert result.returncode == 0, result.stderr  # an entry failure never fails the step
    outputs = dict(
        line.split("=", 1) for line in github_output.read_text(encoding="utf-8").splitlines()
    )
    assert outputs["author_exit"] == "3"
    assert outputs["arbiter_exit"] == ""
    # The stale artifact the failed entry wrote at the out path is gone: the record step
    # can never join it as if the leg succeeded.
    assert not Path(outputs["replies_path"]).exists()
    assert not Path(outputs["arbiter_path"]).exists()

    github_output.write_text("", encoding="utf-8")
    stub = _stub_gate_hub(tmp_path / "ok-run", author_exit=0,
                          arbiter_canary=tmp_path / "ok-run" / "arbiter-called")
    env = {**env, "GATE_HUB_DIR": str(stub), "OUT_DIR": str(tmp_path / "ok-run" / "out")}
    result = _bash(legs["run"], env, tmp_path)
    assert result.returncode == 0, result.stderr
    outputs = dict(
        line.split("=", 1) for line in github_output.read_text(encoding="utf-8").splitlines()
    )
    assert outputs["author_exit"] == "0" and outputs["arbiter_exit"] == "0"
    assert Path(outputs["replies_path"]).exists() and Path(outputs["arbiter_path"]).exists()


def test_materialize_failure_writes_scope_prepare_failed_and_fails_the_step(tmp_path):
    """gate#516 reliability.shadow_scope_failure_unrecorded: a scope-prepare failure must be
    attributable — the step writes scope_prepare_failed for the record step and exits 1."""
    scope = _step(_job(), "Materialize review scope commits")
    assert scope["id"] == "shadow_scope"
    _sparse_scripts(tmp_path)
    (tmp_path / "audit.json").write_bytes(AUDIT_SAMPLE.read_bytes())
    (tmp_path / "runner-temp").mkdir()
    github_output = tmp_path / "github_output"
    github_output.write_text("", encoding="utf-8")
    env = {
        "AUDIT_PATH": str(tmp_path / "audit.json"),
        "RUNNER_TEMP": str(tmp_path / "runner-temp"),
        "GITHUB_OUTPUT": str(github_output),
    }
    # The cwd is not a git repository: every sha probe/fetch fails, the step fails loudly.
    result = _bash(_substitute(scope["run"]), env, tmp_path)
    assert result.returncode != 0
    assert "scope_status=scope_prepare_failed" in github_output.read_text(encoding="utf-8")

    def _git(args: list[str]) -> str:
        return subprocess.run(["git", *args], cwd=tmp_path, check=True,
                              capture_output=True, text=True).stdout.strip()

    _git(["init", "-q"]); _git(["config", "user.email", "t@e"]); _git(["config", "user.name", "t"])
    (tmp_path / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(["add", "-A"]); _git(["commit", "-qm", "base"])
    base = _git(["rev-parse", "HEAD"])
    (tmp_path / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    _git(["add", "-A"]); _git(["commit", "-qm", "change"])
    head = _git(["rev-parse", "HEAD"])
    audit = json.loads(AUDIT_SAMPLE.read_bytes())
    audit.update(head_sha=head, base_sha=base, merge_base_sha=base, candidate_commit_sha=head)
    (tmp_path / "audit.json").write_text(json.dumps(audit), encoding="utf-8")
    github_output.write_text("", encoding="utf-8")
    result = _bash(_substitute(scope["run"]), env, tmp_path)
    assert result.returncode == 0, result.stderr
    assert "REPLY-ARBITER-SHADOW-SCOPE-READY" in result.stdout
    assert github_output.read_text(encoding="utf-8") == ""


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True,
    ).stdout.strip()


def test_scope_step_makes_candidate_merge_commit_descend_from_head(tmp_path):
    """A depth-1 merge checkout hides parents in .git/shallow.

    Fetching head/base at --depth=1 still leaves ``merge-base --is-ancestor
    <head> HEAD`` failing, which is the entry error ``candidate commit must
    descend from the selected PR remote head``. The scope step must repair
    that lineage, and must fail with SCOPE-MISSING lineage when HEAD does not
    descend from the audited head.
    """
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "main")
    _git(origin, "config", "user.email", "t@e")
    _git(origin, "config", "user.name", "t")
    _git(origin, "config", "uploadpack.allowReachableSHA1InWant", "true")
    (origin / "f").write_text("base\n", encoding="utf-8")
    _git(origin, "add", "-A")
    _git(origin, "commit", "-qm", "base")
    base = _git(origin, "rev-parse", "HEAD")
    _git(origin, "checkout", "-q", "-b", "pr")
    (origin / "f").write_text("head\n", encoding="utf-8")
    _git(origin, "add", "-A")
    _git(origin, "commit", "-qm", "head")
    head = _git(origin, "rev-parse", "HEAD")
    _git(origin, "checkout", "-q", "-b", "side")
    (origin / "g").write_text("other\n", encoding="utf-8")
    _git(origin, "add", "-A")
    _git(origin, "commit", "-qm", "other")
    other = _git(origin, "rev-parse", "HEAD")
    _git(origin, "checkout", "-q", "main")
    _git(origin, "merge", "-q", "--no-ff", "pr", "-m", "merge")
    merge = _git(origin, "rev-parse", "HEAD")
    assert subprocess.run(
        ["git", "merge-base", "--is-ancestor", head, merge], cwd=origin,
    ).returncode == 0
    sample = json.loads(AUDIT_SAMPLE.read_bytes())

    def run_scope(job_name: str, name: str, audit: dict) -> tuple[subprocess.CompletedProcess, Path]:
        workspace = tmp_path / name
        subprocess.run(
            ["git", "clone", "-q", "--depth", "1", "--no-local", str(origin), str(workspace)],
            check=True, capture_output=True, text=True,
        )
        assert _git(workspace, "rev-parse", "HEAD") == merge
        assert _git(workspace, "rev-parse", "--is-shallow-repository") == "true"
        scripts = workspace / "_gate-silo-src" / "scripts"
        scripts.parent.mkdir(parents=True)
        scripts.symlink_to(REPO_ROOT / "scripts")
        audit_path = workspace / "audit.json"
        audit_path.write_text(json.dumps(audit), encoding="utf-8")
        runner_temp = workspace / "runner-temp"
        runner_temp.mkdir()
        output = workspace / "github_output"
        output.write_text("", encoding="utf-8")
        scope = _step(_raw()["jobs"][job_name], "Materialize review scope commits")
        result = _bash(_substitute(scope["run"]), {
            "AUDIT_PATH": str(audit_path),
            "RUNNER_TEMP": str(runner_temp),
            "GITHUB_OUTPUT": str(output),
            "GATE_HUB_GIT_MIRROR_DIR": "",
        }, workspace)
        return result, output

    jobs = (
        ("reply_arbiter_shadow", "REPLY-ARBITER-SHADOW-SCOPE-MISSING lineage"),
        ("reply_arbiter_enforce", "REPLY-ARBITER-ENFORCE-SCOPE-MISSING lineage"),
    )
    good = {**sample, "head_sha": head, "base_sha": base, "merge_base_sha": base,
            "candidate_commit_sha": merge}
    bad = {**sample, "head_sha": other, "base_sha": base, "merge_base_sha": base,
           "candidate_commit_sha": merge}
    for job_name, marker in jobs:
        result, output = run_scope(job_name, f"ok-{job_name}", good)
        assert result.returncode == 0, result.stderr
        assert "SCOPE-READY" in result.stdout
        assert output.read_text(encoding="utf-8") == ""
        lineage = subprocess.run(
            ["git", "merge-base", "--is-ancestor", head, "HEAD"], cwd=tmp_path / f"ok-{job_name}",
        )
        assert lineage.returncode == 0, result.stderr
        result, output = run_scope(job_name, f"bad-{job_name}", bad)
        assert result.returncode != 0
        assert marker in result.stderr
        assert "scope_status=scope_prepare_failed" in output.read_text(encoding="utf-8")
