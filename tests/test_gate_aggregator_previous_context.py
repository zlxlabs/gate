"""Domain-focused tests migrated without changing assertions."""
import fcntl
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

def _relation_audit(**finding):
    record = _valid_scoped_primary_record(verdict="pass")
    record["result"] = {"verdict": "pass", "findings": [finding]}
    return record

def _write_relation_audit(tmp_path, finding):
    audit_dir = tmp_path / "audit"
    audit_dir.mkdir()
    (audit_dir / "primary-review-audit.json").write_text(json.dumps(_relation_audit(**finding)))
    return audit_dir

def test_same_finding_id_is_repeat_with_previous_pointer(tmp_path, capsys):
    finding = {
        "id": "same-id", "severity": "minor", "file": "a.py", "line": 3,
        "category": "correctness", "issue": "kept", "acceptance": "kept",
    }
    audit_dir = _write_relation_audit(tmp_path, finding)
    previous = tmp_path / "previous.json"
    previous.write_text(json.dumps({"available": True, "detail": "", "findings": [finding]}))
    assert AGG.main([
        "--annotate-primary-audit", "--audit-path",
        str(audit_dir / "primary-review-audit.json"), "--previous-findings-path", str(previous),
    ]) == 0
    summary = tmp_path / "summary.md"
    rc = AGG.main(_cli_args(audit_dir, summary))
    assert rc == 0
    terminal = json.loads(summary.with_name("gate-terminal.json").read_text())
    item = terminal["finding_relation"]["items"][0]
    assert item["relation_to_previous"] == "repeat"
    assert item["previous_finding_id"] == "same-id"
    assert terminal["finding_relation"]["counts"] == {"new": 0, "repeat": 1, "conflict": 0}
    assert "GATE-FINDING-RELATION-DEGRADED" not in capsys.readouterr().out

def test_opposite_same_location_requirement_is_conflict_and_not_pass(tmp_path):
    current = {
        "id": "round-b", "severity": "major", "file": "scripts/retro/log_acceptance.py", "line": 40,
        "category": "correctness", "issue": "must not advance the lease",
        "acceptance": "leave the lease at evidence",
    }
    previous_finding = {
        "id": "round-a", "severity": "major", "file": "scripts/retro/log_acceptance.py", "line": 40,
        "category": "correctness", "issue": "must advance the lease",
        "acceptance": "advance the lease to closed",
    }
    audit_dir = _write_relation_audit(tmp_path, current)
    previous = tmp_path / "previous.json"
    previous.write_text(json.dumps({"available": True, "detail": "", "findings": [previous_finding]}))
    assert AGG.main([
        "--annotate-primary-audit", "--audit-path",
        str(audit_dir / "primary-review-audit.json"), "--previous-findings-path", str(previous),
    ]) == 0
    summary = tmp_path / "summary.md"
    rc = AGG.main(_cli_args(audit_dir, summary))
    terminal = json.loads(summary.with_name("gate-terminal.json").read_text())
    relation = terminal["finding_relation"]
    assert rc == 1
    assert terminal["gate_result"] != "pass"
    assert relation["review_terminal"] == "manual_required"
    assert relation["counts"]["conflict"] == 1
    assert relation["items"][0]["relation_to_previous"] == "conflict"
    assert relation["items"][0]["previous_finding_id"] == "round-a"
    body = AGG.render_status_panel([AGG._terminal_row(
        terminal, repository="zlxlabs/gate", repository_id=123, pr_number=42,
    )])
    assert "manual_required" in body and "round-a" in body
    same = dict(previous_finding, id="other", acceptance=current["acceptance"], issue=current["issue"])
    assert AGG.relate_findings([current], [same])[0]["relation_to_previous"] == "new"

def test_missing_previous_ledger_marks_new_and_job_succeeds(tmp_path, capsys):
    finding = {
        "id": "only-now", "severity": "minor", "file": "a.py", "line": 1,
        "category": "testing", "issue": "nit", "acceptance": "none",
    }
    audit_dir = _write_relation_audit(tmp_path, finding)
    summary = tmp_path / "summary.md"
    rc = AGG.main(_cli_args(audit_dir, summary))
    out = capsys.readouterr().out
    terminal = json.loads(summary.with_name("gate-terminal.json").read_text())
    item = terminal["finding_relation"]["items"][0]
    assert rc == 0
    assert terminal["gate_result"] == "pass"
    assert terminal["finding_relation"]["history_status"] == "unknown"
    assert terminal["finding_relation"]["open_findings"] == [finding]
    assert item["relation_to_previous"] == "new"
    assert "previous_finding_id" not in item
    assert "GATE-FINDING-RELATION-DEGRADED: source=primary-audit detail=unknown" in out

def _previous_round_fixture_objects():
    ledger_path = ROOT / "tests/fixtures/previous-round-pr1063-ledger.json"
    receipt_path = ROOT / "tests/fixtures/previous-round-pr1063-disposition.json"
    ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    evidence = dict(receipt.get("counterevidence") or {})
    if evidence and "gate_rerun" not in evidence:
        evidence["gate_rerun"] = _gate_rerun(receipt["head_sha"])
        receipt["counterevidence"] = evidence
    receipt_bytes = json.dumps(receipt, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    repository_id = ledger["primary_identity"]["repository_id"]
    ledger_name = (
        f"codex-review-ledger-v2-{repository_id}-{ledger['head_sha']}-"
        f"{ledger['run_id']}-{ledger['run_attempt']}"
    )
    ledger_key = f"d30/{repository_id}/{ledger_name}/ledger.json"
    latest_key = AGG._ledger_latest_key(repository_id, ledger["pr_number"])
    receipt_name = CONV.disposition_receipt_artifact_name(CONV.parse_disposition_receipt(receipt))
    receipt_key = f"d30/{repository_id}/{receipt_name}/{receipt_name}.json"
    ledger_bytes = ledger_path.read_bytes()
    return ledger, receipt, [
        (ledger_key, ledger_bytes),
        (latest_key, ledger_bytes),
        (receipt_key, receipt_bytes),
    ]

def _render_previous_round_fixture(
    tmp_path, monkeypatch, silo_objects, *, silo_configured=True,
    run_id=35989919390, run_attempt=1, review_path=None,
):
    ledger, _, _ = _previous_round_fixture_objects()
    by_key = dict(silo_objects)

    def fake_silo_cli(argv, timeout_s):
        if argv[0] == "list":
            raise AssertionError("previous-round findings must not list Silo objects")
        key = argv[argv.index("--key") + 1]
        dest = argv[argv.index("--dest") + 1]
        body = by_key.get(key)
        if body is None:
            return subprocess.CompletedProcess(argv, 2, stdout="", stderr="Silo object not found")
        Path(dest).write_bytes(body)
        return subprocess.CompletedProcess(argv, 0, stdout=dest, stderr="")

    monkeypatch.setattr(AGG, "_silo_configured", lambda: silo_configured)
    monkeypatch.setattr(AGG, "_silo_cli", fake_silo_cli)
    monkeypatch.setattr(
        AGG, "_silo_objects_under",
        lambda prefix, timeout_s: [(key, raw) for key, raw in silo_objects if key.startswith(prefix)],
    )
    output = tmp_path / "previous-findings.json"
    args = [
        "--render-previous-context",
        "--repository-id", str(ledger["primary_identity"]["repository_id"]),
        "--pr-number", str(ledger["pr_number"]),
        "--run-id", str(run_id),
        "--run-attempt", str(run_attempt),
        "--previous-json", str(output),
    ]
    if review_path is not None:
        args.extend(["--review-previous-json", str(review_path)])
    rc = AGG.main(args)
    return rc, json.loads(output.read_text(encoding="utf-8"))

def test_render_previous_context_keeps_legacy_digest_finding_open(tmp_path, monkeypatch, capsys):
    ledger, _, objects = _previous_round_fixture_objects()
    assert "open_findings" not in ledger["finding_relation"]
    rc, payload = _render_previous_round_fixture(tmp_path, monkeypatch, objects)
    out = capsys.readouterr().out

    assert rc == 0
    assert set(payload) == {"available", "detail", "head_sha", "findings", "dispositions", "open_findings", "previous_run_id", "previous_run_attempt"}
    assert payload["previous_run_attempt"] == ledger["run_attempt"]
    assert payload["available"] is True
    assert payload["head_sha"] == ledger["head_sha"]
    assert payload["findings"] == ledger["review"]["result"]["findings"]
    assert {finding["id"] for finding in payload["open_findings"]} <= {finding["id"] for finding in payload["findings"]}
    assert payload["findings"] and any(
        finding.get("id") == "reliability_alternates_survive_hard_kill"
        for finding in payload["findings"]
    )
    assert payload["dispositions"] == []  # cannot verify a raw-audit digest from ledger bytes
    assert "reliability_alternates_survive_hard_kill" in {finding["id"] for finding in payload["open_findings"]}
    assert "GATE-PREVIOUS-DISPOSITIONS: kept=0 dropped=1" in out

def test_render_previous_context_preserves_full_findings_and_prior_head(tmp_path, monkeypatch):
    ledger, _, objects = _previous_round_fixture_objects()
    expected_findings = list(ledger["review"]["result"]["findings"])
    template = expected_findings[-1]
    for index in range(31 - len(expected_findings)):
        finding = dict(template)
        finding.update(
            id=f"prior-finding-{index:02}",
            severity="minor",
            file=f"src/prior-{index}.py",
            line=index + 1,
            issue=f"prior issue {index}",
            acceptance=f"prior acceptance {index}",
        )
        expected_findings.append(finding)
    expected_findings[-1].update(
        id="prior-major-after-limit",
        severity="major",
        file="src/last-major.py",
        line=91,
        issue="last major finding",
        acceptance="keep the complete old machine fact",
        quote='raw quote with "quotes" and a newline\nthat must survive',
        anchor={"path": "src/last-major.py", "line": 91, "range": [91, 92]},
    )

    latest_key = AGG._ledger_latest_key(
        ledger["primary_identity"]["repository_id"], ledger["pr_number"],
    )
    expanded_objects = []
    for key, raw in objects:
        if key == latest_key:
            entry = json.loads(raw)
            entry["review"]["result"]["findings"] = expected_findings
            raw = json.dumps(entry, ensure_ascii=False).encode("utf-8")
        expanded_objects.append((key, raw))

    rc, payload = _render_previous_round_fixture(tmp_path, monkeypatch, expanded_objects)
    output_path = tmp_path / "previous-findings.json"
    written_payload = json.loads(output_path.read_text(encoding="utf-8"))

    assert rc == 0
    assert written_payload["findings"] == expected_findings
    assert written_payload.get("head_sha") == ledger["head_sha"]
    assert payload["findings"][-1]["severity"] == "major"
    assert payload["findings"][-1]["quote"] == expected_findings[-1]["quote"]
    assert payload["findings"][-1]["anchor"] == expected_findings[-1]["anchor"]

    loaded = AGG.load_previous_round_findings(
        path=str(output_path), repository_id=ledger["primary_identity"]["repository_id"],
        pr_number=ledger["pr_number"], run_id=35989919390, run_attempt=1,
    )
    assert loaded["head_sha"] == ledger["head_sha"]
    assert loaded["findings"] == expected_findings
    tail = expected_findings[-1]
    current = {
        field: tail[field]
        for field in ("id", "severity", "file", "line", "category", "issue", "acceptance")
    }
    relation = AGG.build_finding_relation([current], loaded)
    assert relation["items"][0]["relation_to_previous"] == "repeat"
    assert relation["items"][0]["previous_finding_id"] == "prior-major-after-limit"

def _anchor_git_heads(root: Path, mode: str) -> tuple[Path, str, str, str | None]:
    remote, work = root / "anchor.git", root / "anchor-work"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(remote), str(work)], check=True, capture_output=True)
    def git(*args):
        return subprocess.run(["git", "-C", str(work), *args], check=True,
                              capture_output=True, text=True).stdout.strip()
    git("config", "user.name", "Gate Test")
    git("config", "user.email", "gate@example.invalid")
    path = work / "src" / "check.py"
    path.parent.mkdir()
    old_lines = [*(f"source line {line}" for line in range(1, 17)), "exact source bytes", "tail"]
    path.write_text("\n".join(old_lines) + "\n")
    git("add", "src/check.py")
    git("commit", "-m", "old anchor")
    old_sha = git("rev-parse", "HEAD")
    git("push", "origin", "HEAD:main")
    if mode == "file-deleted":
        git("rm", "--", "src/check.py")
    else:
        if mode == "adjacent":
            new_lines = old_lines[:17] + ["inserted nearby"] + old_lines[17:]
        elif mode in {"shift-delete", "unavailable"}:
            new_lines = old_lines[:16] + ["inserted before quote"] + old_lines[16:]
        elif mode in {"net-delete", "net-zero"}:
            inserted = 1 if mode == "net-delete" else 3
            new_lines = [
                *old_lines[:2], *old_lines[5:8],
                *(f"inserted line {i}" for i in range(inserted)),
                *old_lines[8:11], "replacement before quote", *old_lines[12:],
            ]
        else:
            new_lines = [*old_lines[:16], "replacement source bytes", *old_lines[17:]]
        path.write_text("\n".join(new_lines) + "\n")
        git("add", "src/check.py")
    git("commit", "-m", "next source")
    new_sha = git("rev-parse", "HEAD")
    third_sha = None
    if mode in {"shift-delete", "net-delete"}:
        if mode == "shift-delete":
            new_lines[17] = "replacement source bytes"
        else:
            new_lines.remove("exact source bytes")
        path.write_text("\n".join(new_lines) + "\n")
        git("add", "src/check.py")
        git("commit", "-m", "delete old anchor")
        third_sha = git("rev-parse", "HEAD")
    if mode != "unavailable":
        git("push", "origin", "HEAD:main")
    return remote, old_sha, new_sha, third_sha


@pytest.mark.parametrize("fault,reason", [
    (None, None), ("missing", "SOURCE-DEMAND-REF-MISSING"), ("mismatch", "SOURCE-PIN-MISMATCH"),
    ("prepare", "SOURCE-CLIENT-FAILED"), ("blob", "git_show_failed"),
    ("source-module", "source_module_unavailable"),
])
def test_exact_anchor_reads_only_the_locked_service_mirror(tmp_path, monkeypatch, capsys, fault, reason):
    pc = AGG._PREVIOUS_CONTEXT
    remote, old, new, _ = _anchor_git_heads(tmp_path, "shift-delete")
    root = tmp_path / "service"
    mirror = root / "zlxlabs/repo.git"
    mirror.parent.mkdir(parents=True)
    remote.rename(mirror)

    def git(*argv, **kwargs):
        return subprocess.check_output(["git", "-C", str(mirror), *argv], text=True, **kwargs).strip()

    if fault == "blob":
        new = git("-c", "user.name=Gate", "-c", "user.email=gate@example.invalid",
                  "commit-tree", git("rev-parse", f"{old}^{{tree}}"), "-p", old, input="same tree\n")
        blob = git("rev-parse", f"{old}:src/check.py")
        (mirror / "objects" / blob[:2] / blob[2:]).unlink()
    git("update-ref", f"refs/demand/{old}", old)
    if fault != "missing":
        git("update-ref", f"refs/demand/{new}", old if fault == "mismatch" else new)
    git("replace", new, old)
    (root / "SOURCE-MODE").write_text("service\n")
    lock = mirror / "consume.lock"
    lock.touch()
    prepare_log = tmp_path / "prepare.jsonl"
    prepare = root / "git-source-prepare"
    prepare.write_text(
        f"#!{sys.executable}\nimport fcntl, json, sys\n"
        f"with open({str(prepare_log)!r}, 'a') as log: print(json.dumps(sys.argv[1:]), file=log)\n"
        f"with open({str(lock)!r}) as lock: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        f"if {fault == 'prepare'!r}: sys.exit(23)\n"
        "print('GIT-SOURCE-PREPARE-V1 {\"source\":\"hit\"}', file=sys.stderr)\n"
    )
    prepare.chmod(0o755)
    monkeypatch.setenv("GATE_HUB_GIT_MIRROR_DIR", str(root))
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "")
    if fault == "source-module":
        monkeypatch.setattr(pc, "GATE_ROOT", tmp_path)
        reason += f": {tmp_path}/scripts/gate_source.py"
    real_run, reads = subprocess.run, []

    def read_locked(argv, **kwargs):
        if argv[0] == "git":
            assert not {"fetch", "remote", "init"}.intersection(argv)
            if kwargs.get("cwd") is not None:
                assert kwargs["cwd"] == mirror
                env = kwargs["env"]
                assert [env[k] for k in ("GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0", "GIT_NO_REPLACE_OBJECTS")] == [
                    "safe.directory", str(mirror), "1",
                ]
                with lock.open() as handle, pytest.raises(BlockingIOError):
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                reads.extend(argv[1:])
        return real_run(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", read_locked)
    result = pc.collect_anchor_updates(
        findings=[{"id": "p1", "file": "src/check.py", "line": 17, "quote": "exact source bytes"}],
        repository="zlxlabs/repo", previous_head_sha=old, current_head_sha=new, token="test-token",
    )
    assert result == (None if fault else {"p1": 18})
    if fault:
        assert f"GATE-ANCHOR-CLOSURE-UNAVAILABLE reason={reason}" in capsys.readouterr().out
    prepared = [json.loads(line) for line in prepare_log.read_text().splitlines()] if prepare_log.exists() else []
    heads = () if fault == "source-module" else (old,) if fault == "prepare" else (old, new)
    assert [args[:5] for args in prepared] == [
        ["--repository", "zlxlabs/repo", "--commit", sha, "--deadline-epoch"] for sha in heads
    ]
    assert all(len(args) == 6 and int(args[5]) > 0 for args in prepared)
    if not fault:
        assert {"ls-tree", "diff", "show"} <= set(reads)
    assert (mirror / "objects").is_dir() and lock.is_file()


def test_exact_anchor_shares_total_git_deadline(tmp_path, monkeypatch):
    pc = AGG._PREVIOUS_CONTEXT
    remote, old, new, _ = _anchor_git_heads(tmp_path, "shift-delete")
    monkeypatch.delenv("GATE_HUB_GIT_MIRROR_DIR", raising=False)
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{remote}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "https://github.com/zlxlabs/repo.git")
    real_run, budgets = subprocess.run, []

    def record_timeout(argv, **kwargs):
        budgets.append(kwargs["timeout"])
        return real_run(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", record_timeout)
    assert pc.collect_anchor_updates(
        findings=[{"id": "p1", "file": "src/check.py", "line": 17, "quote": "exact source bytes"}],
        repository="zlxlabs/repo", previous_head_sha=old, current_head_sha=new, token="test-token",
    ) == {"p1": 18}
    assert len(budgets) >= 8
    assert all(0 < budget <= 30 for budget in budgets)
    assert all(later < earlier for earlier, later in zip(budgets, budgets[1:]))


@pytest.mark.parametrize("mode,expected_line", [("net-delete", 15), ("net-zero", 17)])
def test_exact_anchor_accumulates_hunks_before_quote(tmp_path, monkeypatch, mode, expected_line):
    remote, old, new, _ = _anchor_git_heads(tmp_path, mode)
    monkeypatch.delenv("GATE_HUB_GIT_MIRROR_DIR", raising=False)
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{remote}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "https://github.com/zlxlabs/repo.git")
    diff = subprocess.check_output(
        ["git", "-C", str(remote), "diff", "--unified=0", old, new, "--", "src/check.py"], text=True,
    )
    assert [line.split()[1] for line in diff.splitlines() if line.startswith("@@ ")] == ["-3,3", "-8,0", "-12"]
    assert AGG._PREVIOUS_CONTEXT.collect_anchor_updates(
        findings=[
            {"id": "between-hunks", "file": "src/check.py", "line": 7, "quote": "source line 7"},
            {"id": "after-hunks", "file": "src/check.py", "line": 17, "quote": "exact source bytes"},
        ],
        repository="zlxlabs/repo", previous_head_sha=old, current_head_sha=new, token="test-token",
    ) == {"between-hunks": 4, "after-hunks": expected_line}


@pytest.mark.parametrize(
    "case",
    [
        ("primary_review_v2_with_tier.json", "none", "new", ["open-with-evidence", "new-current"], "fail"),
        ("primary_review_v2_with_tier.json", "none", "silent", ["open-with-evidence"], "pass"),
        ("primary_review_v2_with_withdrawal.json", "actual", "silent", [], "pass"),
        ("primary_review_v2_with_withdrawal.json", "actual", "same", ["reliability_alternates_survive_hard_kill"], "fail"),
        ("primary_review_v2_with_withdrawal.json", "actual", "mapped", ["reliability_alternates_survive_hard_kill", "mapped-current"], "fail"),
        ("primary_review_v2_with_withdrawal.json", "blank", "silent", ["reliability_alternates_survive_hard_kill"], "pass"),
        ("primary_review_v2_with_withdrawal.json", "unknown", "silent", ["reliability_alternates_survive_hard_kill"], "pass"),
        ("primary_review_v2_with_withdrawal.json", "missing", "silent", ["reliability_alternates_survive_hard_kill"], "pass"),
        ("primary_review_v2_with_withdrawal.json", "empty", "silent", ["reliability_alternates_survive_hard_kill"], "pass"),
        ("primary_review_v2_with_tier.json", "none", "new", ["new-current"], "fail", "changed"),
        ("primary_review_v2_with_tier.json", "none", "silent", [], "pass", "file-deleted"),
        ("primary_review_v2_with_tier.json", "none", "silent", ["open-with-evidence"], "pass", "adjacent"),
        ("primary_review_v2_with_tier.json", "none", "new", ["open-with-evidence", "new-current"], "fail", "shift-delete"),
        ("primary_review_v2_with_tier.json", "none", "silent", ["open-with-evidence"], "pass", "net-delete"),
        ("primary_review_v2_with_tier.json", "none", "same", ["open-with-evidence"], "fail", "changed"),
        ("primary_review_v2_with_tier.json", "none", "mapped", ["open-with-evidence", "mapped-current"], "fail", "changed"),
        ("primary_review_v2_with_tier.json", "none", "silent", ["open-with-evidence"], "pass", "unavailable"),
        ("primary_review_v2_with_tier.json", "none", "silent", ["open-with-evidence"], "pass", "missing-quote"),
        ("primary_review_v2_with_tier.json", "none", "silent", ["open-with-evidence"], "pass", "wrong-quote"),
        ("primary_review_v2_with_tier.json", "none", "silent", ["open-with-evidence"], "pass", "line-null"),
        ("primary_review_v2_with_tier.json", "none", "silent", ["open-with-evidence"], "unavailable", "review-unavailable"),
    ],
    ids=["old-plus-new", "old-plus-empty", "withdrawal-closes", "same-id-wins", "stable-key-wins",
         "blank-reason-preserves", "unknown-id-preserves", "missing-withdrawal-preserves", "empty-withdrawals-preserves",
         "anchor-deleted", "file-deleted", "adjacent-insertion-preserves", "shift-before-delete-three-rounds",
         "net-deletion-shifts-and-then-closes", "re-report-preserves", "mapped-report-preserves",
         "fetch-unavailable-preserves", "missing-quote-preserves", "wrong-quote-preserves",
         "line-null-preserves", "unavailable-review-preserves"],
)
def test_silent_round_carries_open_finding_through_ledger_jsonl(
    tmp_path, case,
):
    audit_fixture, withdrawal_case, report_case, expected_ids, expected_gate = case[:5]
    anchor_case = case[5] if len(case) > 5 else "none"
    ledger_script = ROOT / ".github" / "actions" / "review-ledger" / "build_ledger.py"
    prior_id = (
        "reliability_alternates_survive_hard_kill"
        if audit_fixture.endswith("with_withdrawal.json") else "open-with-evidence"
    )
    finding = {
        "id": prior_id, "severity": "major", "file": "src/check.py", "line": 17,
        "category": "correctness", "issue": "the quote must remain open",
        "acceptance": "retain the original anchor", "quote": "exact source bytes",
        "anchor": {"path": "src/check.py", "line": 17, "range": [17, 18]},
    }
    remote = None
    previous_head, current_head = "a" * 40, "b" * 40
    third_head = None
    if anchor_case in {
        "changed", "file-deleted", "adjacent", "shift-delete", "net-delete", "same", "mapped",
        "unavailable", "missing-quote", "wrong-quote",
    }:
        remote, previous_head, current_head, third_head = _anchor_git_heads(tmp_path, anchor_case)
    if anchor_case == "line-null":
        finding.update(line=None)
        finding.pop("quote"); finding.pop("anchor")
    elif anchor_case == "missing-quote":
        finding.pop("quote")
    elif anchor_case == "wrong-quote":
        finding["quote"] = " exact source bytes "
    round_dir = tmp_path / "round-2"
    audit_dir = round_dir / "audit"
    audit_dir.mkdir(parents=True)
    identity = AGG.Identity(repository_id=123, head_sha=current_head, run_id=1000, run_attempt=1, pr=42)
    audit_bytes = (ROOT / "tests" / "data" / audit_fixture).read_bytes()
    audit = json.loads(audit_bytes)
    if audit_fixture.endswith("with_withdrawal.json"):
        # This is the captured producer result; adapter metadata contains local paths.
        canonical_producer_bytes = json.dumps(audit, ensure_ascii=False, separators=(",", ":")).encode()
        assert hashlib.sha256(canonical_producer_bytes).hexdigest() == "7a5df2c44f5664436ceb93ada76cc3723ce0b74424b72e56ad842918633913e7"
        audit = json.loads((ROOT / "tests" / "data" / "primary_review_v2_with_tier.json").read_bytes())
        audit["result"].update(json.loads(audit_bytes)["result"])
    if withdrawal_case == "actual":
        assert audit["result"]["withdrawals"] == [{
            "finding_id": prior_id,
            "reason": "The current review confirmed each job uses a disposable container, so this state cannot survive the job.",
        }]
    audit.update(repository="zlxlabs/gate", repository_id=123, pr=42, run_id=identity.run_id,
                 run_attempt=1, head_sha=identity.head_sha)
    if anchor_case in {"changed", "shift-delete"} and report_case == "new":
        verdict = "fail"
    elif anchor_case == "review-unavailable":
        verdict = "unavailable"
    else:
        verdict = "pass"
    audit["verdict"] = audit["result"]["verdict"] = verdict
    if withdrawal_case == "blank":
        audit["result"]["withdrawals"][0]["reason"] = "  "
    elif withdrawal_case == "unknown":
        audit["result"]["withdrawals"][0]["finding_id"] = "unknown-finding"
    elif withdrawal_case == "missing":
        audit["result"].pop("withdrawals")
    elif withdrawal_case == "empty":
        audit["result"]["withdrawals"] = []
    elif withdrawal_case == "none":
        audit["result"].pop("withdrawals", None)
    if report_case == "new":
        current_findings = [{
            "id": "new-current", "severity": "major", "file": "src/new-check.py", "line": 29,
            "category": "correctness", "issue": "a distinct current-round finding",
            "acceptance": "retain this finding with the historical open finding",
        }]
    elif report_case == "same":
        current_findings = [{**finding, "quote": "rechecked source bytes"}]
    elif report_case == "mapped":
        current_findings = [{
            **finding, "id": "mapped-current", "issue": "a newly reported claim at the same location",
            "acceptance": "review the changed claim at the same location",
        }]
    else:
        current_findings = []
    audit["result"]["findings"] = current_findings
    original_receipt_audit = {
        field: audit["result"].get(field)
        for field in ("finding_dispositions", "final_finding_dispositions")
    }
    audit_path = audit_dir / "primary-review-audit.json"
    audit_path.write_text(json.dumps(audit), encoding="utf-8")
    previous_path = round_dir / "previous-findings.json"
    previous_path.write_text(json.dumps({
        "available": True, "detail": "", "head_sha": previous_head, "findings": [finding],
    }), encoding="utf-8")

    clean_env = os.environ.copy()
    for key in ("SILO_ENDPOINT", "SILO_STORE", "GITHUB_TOKEN", "GH_TOKEN", "GITHUB_REPOSITORY",
                "REPOSITORY_ID", "HEAD_SHA", "RUN_ID", "RUN_ATTEMPT", "PR_NUMBER"):
        clean_env.pop(key, None)
    if anchor_case != "none":
        clean_env.update({"GITHUB_REPOSITORY": "zlxlabs/gate", "REPOSITORY_ID": "123",
                          "HEAD_SHA": current_head, "RUN_ID": "1000", "RUN_ATTEMPT": "1",
                          "PR_NUMBER": "42", "GH_TOKEN": "fixture-token"})
    if remote is not None:
        git_home = tmp_path / "git-home"
        git_home.mkdir()
        git_config = git_home / ".gitconfig"
        git_config.write_text(
            f'[url "file://{remote}"]\n\tinsteadOf = https://github.com/zlxlabs/gate.git\n',
            encoding="utf-8",
        )
        clean_env.update(HOME=str(git_home), GIT_CONFIG_GLOBAL=str(git_config))
    annotation = subprocess.run([
        sys.executable, str(MODULE_PATH), "--annotate-primary-audit",
        "--audit-path", str(audit_path), "--previous-findings-path", str(previous_path),
    ], cwd=ROOT, env=clean_env, capture_output=True, text=True, check=False)
    assert annotation.returncode == 0, annotation.stderr
    if withdrawal_case == "blank":
        assert "GATE-WITHDRAWAL-IGNORED: invalid explicit withdrawal record" in annotation.stdout
    audit_bytes = audit_path.read_bytes()
    annotated_audit = json.loads(audit_bytes)
    assert annotated_audit["finding_relation"]["history_status"] == "available"
    expected_line = {"shift-delete": 18, "net-delete": 15}.get(anchor_case, finding["line"])
    expected_carry = {**finding, "line": expected_line}
    expected_open_findings = [expected_carry, *current_findings]
    if report_case == "same":
        expected_open_findings = [{**finding, **current_findings[0]}]
    if withdrawal_case == "actual" and report_case == "silent":
        expected_open_findings = []
    if anchor_case == "file-deleted" or (anchor_case == "changed" and report_case == "new"):
        expected_open_findings = current_findings
    assert annotated_audit["finding_relation"]["open_findings"] == expected_open_findings
    assert [item["id"] for item in annotated_audit["finding_relation"]["open_findings"]] == expected_ids
    assert [item["id"] for item in annotated_audit["result"]["findings"]] == [item["id"] for item in current_findings]
    expected_counts = {
        "new": int(report_case == "new"),
        "repeat": int(report_case == "same"),
        "conflict": int(report_case == "mapped"),
    }
    assert annotated_audit["finding_relation"]["counts"] == expected_counts
    assert [item["id"] for item in annotated_audit["finding_relation"]["items"]] == [
        item["id"] for item in current_findings
    ]
    if anchor_case == "shift-delete":
        assert annotated_audit["result"]["findings"] == [
            {**current_findings[0], "relation_to_previous": "new"}
        ]
        assert annotated_audit["finding_relation"]["items"][0]["line"] == current_findings[0]["line"]
    assert {field: annotated_audit["result"].get(field) for field in original_receipt_audit} == original_receipt_audit
    assert annotated_audit["result"].get("withdrawals") == audit["result"].get("withdrawals")

    summary = round_dir / "summary.md"
    primary_result = (
        "failure" if anchor_case == "review-unavailable"
        or (anchor_case in {"changed", "shift-delete"} and report_case == "new") else "success"
    )
    gate_args = _cli_args(audit_dir, summary, identity=identity, primary_result=primary_result)
    empty_silo_store = round_dir / "empty_silo_store.py"
    empty_silo_store.write_text(
        "import sys\n"
        "args = sys.argv[1:]\n"
        f"expected = ['list', '--prefix', 'd30/{identity.repository_id}/gate-disposition-receipt-v3-', '--dest']\n"
        "if len(args) != 5 or args[:4] != expected:\n"
        "    raise SystemExit(2)\n",
        encoding="utf-8",
    )
    gate_env = {key: value for key, value in clean_env.items() if key != "GH_TOKEN"}
    gate_env.update(SILO_ENDPOINT="local-test", SILO_STORE=str(empty_silo_store))
    gate = subprocess.run(
        [sys.executable, str(MODULE_PATH), *gate_args], cwd=ROOT, env=gate_env,
        capture_output=True, text=True, check=False,
    )
    assert gate.returncode == (1 if expected_gate in {"fail", "unavailable"} else 0), gate.stderr
    terminal_path = summary.with_name("gate-terminal.json")
    terminal_bytes = terminal_path.read_bytes()
    terminal = json.loads(terminal_bytes)
    assert terminal["gate_result"] == expected_gate
    assert terminal["finding_relation"]["open_findings"] == expected_open_findings
    assert [item["id"] for item in terminal["finding_relation"]["open_findings"]] == expected_ids
    assert terminal["finding_relation"]["items"] == annotated_audit["finding_relation"]["items"]
    assert terminal["finding_relation"]["counts"] == expected_counts
    if current_findings:
        legacy_round = round_dir / "legacy"
        legacy_dir = legacy_round / "audit"
        legacy_dir.mkdir(parents=True)
        (legacy_dir / "primary-review-audit.json").write_text(
            json.dumps(audit), encoding="utf-8",
        )
        legacy_summary = legacy_round / "summary.md"
        legacy_gate = subprocess.run(
            [sys.executable, str(MODULE_PATH), *_cli_args(
                legacy_dir, legacy_summary, identity=identity,
                primary_result="failure" if anchor_case in {"changed", "shift-delete"} and report_case == "new" else "success")],
            cwd=ROOT, env=gate_env, capture_output=True, text=True, check=False,
        )
        assert legacy_gate.returncode == 1, legacy_gate.stderr
        legacy_terminal = json.loads(legacy_summary.with_name("gate-terminal.json").read_bytes())
        assert legacy_terminal["gate_result"] == "fail"  # current P1 blocks without relation metadata too
        assert legacy_terminal["finding_relation"]["history_status"] == "unknown"
        assert [item["id"] for item in legacy_terminal["finding_relation"]["open_findings"]] == [
            item["id"] for item in current_findings
        ]

    preflight_path = round_dir / "preflight.json"
    preflight_path.write_text(json.dumps({
        "diff_lines": 100, "classification": "single", "review_plan": "single",
        "thresholds": {"single_turn_lines": 4000},
    }), encoding="utf-8")
    output_path = round_dir / "ledger.jsonl"
    ledger = subprocess.run([
        sys.executable, str(ledger_script), "--audit-path", str(audit_path),
        "--preflight-path", str(preflight_path), "--install-path", str(round_dir / "missing-install.json"),
        "--terminal-path", str(terminal_path), "--output", str(output_path),
        "--repository", "zlxlabs/gate", "--pr-number", "42", "--run-id", str(identity.run_id),
        "--run-attempt", "1", "--head-sha", identity.head_sha, "--expected-repository-id", "123",
        "--expected-base-sha", audit["base_sha"], "--expected-caller-sha", audit["caller_sha"],
        "--expected-reusable-workflow-sha", audit["reusable_workflow_sha"], "--codex-expected", "true",
    ], cwd=ROOT, env=clean_env, capture_output=True, text=True, check=False)
    assert ledger.returncode == 0, ledger.stderr
    ledger_bytes = output_path.read_bytes()
    assert ledger_bytes.endswith(b"\n")
    ledger_entry = json.loads(ledger_bytes.splitlines()[0])
    assert ledger_entry["finding_relation"]["open_findings"] == expected_open_findings
    assert [item["id"] for item in ledger_entry["finding_relation"]["open_findings"]] == expected_ids
    assert ledger_entry["finding_relation"]["items"] == annotated_audit["finding_relation"]["items"]
    assert ledger_entry["finding_relation"]["counts"] == expected_counts

    silo_store = round_dir / "silo_store.py"
    silo_store.write_text(
        "import os, shutil, sys\n"
        "args = sys.argv[1:]\n"
        "if args[0] == 'get':\n"
        "    shutil.copyfile(os.environ['C7_LEDGER_PATH'], args[args.index('--dest') + 1])\n"
        "elif args[0] != 'list':\n"
        "    raise SystemExit(2)\n",
        encoding="utf-8",
    )
    loader_env = {**clean_env, "SILO_ENDPOINT": "local-test", "SILO_STORE": str(silo_store),
                  "C7_LEDGER_PATH": str(output_path)}
    previous_round_path = round_dir / "next-round-findings.json"
    loader = subprocess.run([
        sys.executable, str(MODULE_PATH), "--render-previous-context", "--repository-id", "123",
        "--pr-number", "42", "--run-id", "1001", "--run-attempt", "1",
        "--previous-json", str(previous_round_path),
    ], cwd=ROOT, env=loader_env, capture_output=True, text=True, check=False)
    assert loader.returncode == 0, loader.stderr
    previous_bytes = previous_round_path.read_bytes()
    if anchor_case == "review-unavailable":
        assert json.loads(previous_bytes)["detail"] == "silo-ledger-latest-unreviewed"
    else:
        assert json.loads(previous_bytes)["findings"] == expected_open_findings
        assert [item["id"] for item in json.loads(previous_bytes)["findings"]] == expected_ids
    if third_head is not None:
        third_audit = json.loads(audit_path.read_bytes())
        third_audit.pop("finding_relation")
        third_audit.update(run_id=1001, head_sha=third_head, verdict="pass")
        third_audit["result"].update(verdict="pass", findings=[])
        third_path = audit_dir / "round-3-primary-review-audit.json"
        third_path.write_text(json.dumps(third_audit), encoding="utf-8")
        third_env = {**clean_env, "HEAD_SHA": third_head, "RUN_ID": "1001"}
        third_annotation = subprocess.run([
            sys.executable, str(MODULE_PATH), "--annotate-primary-audit",
            "--audit-path", str(third_path), "--previous-findings-path", str(previous_round_path),
        ], cwd=ROOT, env=third_env, capture_output=True, text=True, check=False)
        assert third_annotation.returncode == 0, third_annotation.stderr
        closed_audit = json.loads(third_path.read_bytes())
        assert closed_audit["result"]["findings"] == []
        assert closed_audit["finding_relation"]["open_findings"] == current_findings
        assert closed_audit["finding_relation"]["items"] == []
    if (withdrawal_case == "actual" and report_case == "silent") or (anchor_case == "changed" and report_case == "new"):
        reopened = json.loads(audit_path.read_bytes())
        reopened.pop("finding_relation")
        reopened.update(run_id=1001, head_sha="c" * 40)
        reopened["result"]["findings"] = [finding]
        reopened["result"]["withdrawals"] = []
        reopened_path = audit_dir / "reopened-primary-audit.json"
        reopened_path.write_text(json.dumps(reopened), encoding="utf-8")
        result = subprocess.run([
            sys.executable, str(MODULE_PATH), "--annotate-primary-audit",
            "--audit-path", str(reopened_path), "--previous-findings-path", str(previous_round_path),
        ], cwd=ROOT, env=clean_env, capture_output=True, text=True, check=False)
        assert result.returncode == 0, result.stderr
        reopened_relation = json.loads(reopened_path.read_bytes())["finding_relation"]
        expected_reopened_ids = [prior_id] if withdrawal_case == "actual" else ["new-current", prior_id]
        assert [item["id"] for item in reopened_relation["open_findings"]] == expected_reopened_ids
        assert reopened_relation["counts"] == {"new": 1, "repeat": 0, "conflict": 0}

def test_render_previous_context_keeps_same_head_older_attempt(tmp_path, monkeypatch):
    ledger, _, objects = _previous_round_fixture_objects()
    rc, payload = _render_previous_round_fixture(
        tmp_path, monkeypatch, objects,
        run_id=ledger["run_id"], run_attempt=ledger["run_attempt"] + 1,
    )

    assert rc == 0
    assert payload["available"] is True
    assert payload.get("head_sha") == ledger["head_sha"]
    assert payload["findings"] == ledger["review"]["result"]["findings"]

@pytest.mark.parametrize("latest_state", ["same-attempt", "future-attempt"])
def test_render_previous_context_degrades_current_or_future_attempt(tmp_path, monkeypatch, capsys, latest_state):
    ledger, _, objects = _previous_round_fixture_objects()
    run_attempt = ledger["run_attempt"]
    if latest_state == "future-attempt":
        latest_key = AGG._ledger_latest_key(ledger["primary_identity"]["repository_id"], ledger["pr_number"])
        future_objects = []
        for key, raw in objects:
            if key == latest_key:
                entry = json.loads(raw)
                entry["run_attempt"] += 1
                entry["primary_identity"]["run_attempt"] += 1
                raw = json.dumps(entry, ensure_ascii=False).encode("utf-8")
            future_objects.append((key, raw))
        objects = future_objects
    rc, payload = _render_previous_round_fixture(
        tmp_path, monkeypatch, objects, run_id=ledger["run_id"], run_attempt=run_attempt,
    )

    assert rc == 0
    assert payload == {"available": False, "detail": "silo-ledger-latest-not-prior", "head_sha": None, "findings": [], "dispositions": [], "open_findings": []}
    assert (
        "GATE-FINDING-RELATION-DEGRADED: source=previous-ledger "
        "detail=silo-ledger-latest-not-prior"
    ) in capsys.readouterr().out

def test_render_previous_context_keeps_missing_prior_head_unknown(tmp_path, monkeypatch):
    ledger, _, objects = _previous_round_fixture_objects()
    latest_key = AGG._ledger_latest_key(
        ledger["primary_identity"]["repository_id"], ledger["pr_number"],
    )
    no_head_objects = []
    for key, raw in objects:
        if key == latest_key:
            entry = json.loads(raw)
            entry.pop("head_sha")
            raw = json.dumps(entry, ensure_ascii=False).encode("utf-8")
        no_head_objects.append((key, raw))

    rc, payload = _render_previous_round_fixture(tmp_path, monkeypatch, no_head_objects)
    output_path = tmp_path / "previous-findings.json"
    loaded = AGG.load_previous_round_findings(
        path=str(output_path), repository_id=ledger["primary_identity"]["repository_id"],
        pr_number=ledger["pr_number"], run_id=35989919390, run_attempt=1,
    )

    assert rc == 0
    assert ledger["primary_identity"]["head_sha"]
    assert "head_sha" in payload
    assert payload["head_sha"] is None
    assert "head_sha" in loaded
    assert loaded["head_sha"] is None
    assert loaded["available"] is False
    assert loaded["detail"] == "silo-ledger-latest-unreviewed"
    assert loaded["findings"] == []

def test_render_previous_context_drops_invalid_dispositions_and_reports_count(tmp_path, monkeypatch, capsys):
    ledger, valid, objects = _previous_round_fixture_objects()
    base_key, _ = objects[-1]
    audit = {**ledger["primary_identity"], **ledger["review"]}
    base = {**valid, "audit_digest": CONV.canonical_audit_digest(audit)}
    repo_objects = [*objects[:-1], (base_key, json.dumps(base).encode())]
    for suffix, mutate in (
        ("missing-pointer", lambda item: item["counterevidence"].pop("pointer")),
        ("confirmed", lambda item: item["counterevidence"].update(result="confirmed")),
    ):
        invalid = json.loads(json.dumps(base))
        mutate(invalid)
        repo_objects.append((f"{base_key}-{suffix}", json.dumps(invalid).encode("utf-8")))

    _, payload = _render_previous_round_fixture(tmp_path, monkeypatch, repo_objects)
    out = capsys.readouterr().out

    assert len(payload["dispositions"]) == 1
    assert payload["dispositions"][0]["finding_id"] == valid["finding_id"]
    assert "GATE-PREVIOUS-DISPOSITIONS: kept=1 dropped=2" in out

def test_render_previous_context_writes_only_previous_findings_json(tmp_path, monkeypatch):
    _, _, objects = _previous_round_fixture_objects()
    before = {path.name for path in tmp_path.iterdir()}
    rc, payload = _render_previous_round_fixture(tmp_path, monkeypatch, objects)
    assert rc == 0
    assert set(payload) == {"available", "detail", "head_sha", "findings", "dispositions", "open_findings", "previous_run_id", "previous_run_attempt"}
    assert {path.name for path in tmp_path.iterdir()} - before == {"previous-findings.json"}

def test_render_previous_context_rejects_output_flag(tmp_path, monkeypatch):
    ledger, _, objects = _previous_round_fixture_objects()
    monkeypatch.setattr(AGG, "_silo_configured", lambda: True)
    monkeypatch.setattr(
        AGG, "_silo_objects_under",
        lambda prefix, timeout_s: [(key, raw) for key, raw in objects if key.startswith(prefix)],
    )
    target = tmp_path / "x"
    with pytest.raises(SystemExit):
        AGG.main([
            "--render-previous-context",
            "--repository-id", str(ledger["primary_identity"]["repository_id"]),
            "--pr-number", str(ledger["pr_number"]),
            "--run-id", "35989919390",
            "--run-attempt", "1",
            "--output", str(target),
            "--previous-json", str(tmp_path / "previous-findings.json"),
        ])
    assert not target.exists()

def test_render_previous_context_limits_dispositions_and_projects_deferred(tmp_path, monkeypatch, capsys):
    from datetime import datetime, timedelta, timezone

    ledger, template, _ = _previous_round_fixture_objects()
    finding = ledger["review"]["result"]["findings"][-1]
    long_finding_id = "finding-" + "x" * 260
    ledger["review"]["result"]["findings"] = [
        {**finding, "id": long_finding_id if i == 34 else f"finding-{i:02}", "line": i + 1, "gate_action": "must_respond"}
        for i in range(35)
    ]
    audit = {**ledger["primary_identity"], **ledger["review"]}
    template.update(audit_digest=CONV.canonical_audit_digest(audit), finding_key="")
    repo_id = template["repository_id"]
    receipts = []
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    for index in range(35):
        item = json.loads(json.dumps(template))
        item["finding_id"] = long_finding_id if index == 34 else f"finding-{index:02}"
        item["approved_at"] = (start + timedelta(minutes=index)).isoformat().replace("+00:00", "Z")
        item["reason"] = "r" * 300
        item["counterevidence"]["command"] = "c" * 300
        item["counterevidence"]["output"] = "o" * 300
        item["counterevidence"]["pointer"] = "p" * 300
        if index == 34:
            item["disposition"] = "deferred"
            item.pop("counterevidence")
            item["tracking_issue"] = "#123"
        receipts.append((f"d30/{repo_id}/gate-disposition-receipt-v3-test-{index}/receipt.json", json.dumps(item).encode()))
    latest_key = AGG._ledger_latest_key(int(repo_id), ledger["pr_number"])
    _, payload = _render_previous_round_fixture(
        tmp_path, monkeypatch, [(latest_key, json.dumps(ledger).encode()), *receipts],
    )
    out = capsys.readouterr().out

    assert len(payload["dispositions"]) == 30
    expected_ids = [long_finding_id] + [f"finding-{i:02}" for i in range(33, 4, -1)]
    assert [item["finding_id"] for item in payload["dispositions"]] == expected_ids
    assert payload["dispositions"][0]["finding_id"] == long_finding_id
    assert payload["dispositions"][0]["counterevidence"] is None
    assert payload["dispositions"][0]["tracking_issue"] == "#123"
    assert all(
        len(value) <= 240
        for item in payload["dispositions"]
        for key, value in item.items()
        if key != "finding_id"
        for value in _string_values(value)
    )
    assert "GATE-PREVIOUS-DISPOSITIONS: kept=30 dropped=5" in out


# gate-hub scripts/review/previous_round_context.py top-level contract:
# required available/detail/findings/dispositions, optional head_sha/
# open_findings/previous_run_id. previous_run_attempt is rejected.
_GATE_HUB_PREVIOUS_ROUND_KEYS = {
    "available", "detail", "findings", "dispositions",
    "head_sha", "open_findings", "previous_run_id",
}
_REVIEW_AVAILABLE_KEYS = {
    "available", "detail", "head_sha", "findings", "open_findings", "dispositions",
}


def _projection_silo(tmp_path, body):
    body_path = tmp_path / "ledger-body.jsonl"
    if body is not None:
        body_path.write_bytes(body)
    store = tmp_path / "fake_silo.py"
    store.write_text(
        "import pathlib, shutil, sys\n"
        f"body = pathlib.Path({str(body_path)!r})\n"
        "args = sys.argv[1:]\n"
        "if args[0] == 'list':\n"
        "    raise SystemExit(0)\n"
        "if args[0] != 'get' or not body.is_file():\n"
        "    raise SystemExit(2)\n"
        "dest = pathlib.Path(args[args.index('--dest') + 1])\n"
        "dest.parent.mkdir(parents=True, exist_ok=True)\n"
        "shutil.copyfile(body, dest)\n",
        encoding="utf-8",
    )
    return store


def _run_render_previous_cli(tmp_path, store):
    full = tmp_path / "previous-findings.json"
    review = tmp_path / "previous-findings-review.json"
    env = os.environ.copy()
    env["SILO_ENDPOINT"] = "https://silo.example.test:9000"
    env["SILO_STORE"] = str(store)
    for key in ("REPOSITORY_ID", "HEAD_SHA", "RUN_ID", "RUN_ATTEMPT", "PR_NUMBER", "GITHUB_REPOSITORY"):
        env.pop(key, None)
    proc = subprocess.run(
        [
            sys.executable, str(MODULE_PATH), "--render-previous-context",
            "--repository-id", "1293158679", "--pr-number", "1063",
            "--run-id", "35989919390", "--run-attempt", "1",
            "--previous-json", str(full), "--review-previous-json", str(review),
        ],
        cwd=ROOT, env=env, capture_output=True, text=True, check=False,
    )
    return proc, full, review


def test_review_previous_json_matches_gate_hub_contract_bytes(tmp_path):
    # Real CLI bytes: the review file is the gate-hub contract, the ledger
    # file keeps previous_run_id / previous_run_attempt for annotate.
    body = (ROOT / "tests/fixtures/previous-round-pr1063-ledger.json").read_bytes()
    proc, full, review = _run_render_previous_cli(tmp_path, _projection_silo(tmp_path, body))
    assert proc.returncode == 0, proc.stderr
    full_bytes = full.read_bytes()
    review_bytes = review.read_bytes()
    full_payload = json.loads(full_bytes)
    review_payload = json.loads(review_bytes)
    assert full_payload["previous_run_id"] == 35987744407
    assert full_payload["previous_run_attempt"] == 1
    assert set(review_payload) == _REVIEW_AVAILABLE_KEYS
    assert set(review_payload) <= _GATE_HUB_PREVIOUS_ROUND_KEYS
    assert review_payload["available"] is True
    assert review_payload["findings"] == full_payload["findings"]
    assert review_payload["open_findings"] == full_payload["open_findings"]
    assert review_payload["dispositions"] == full_payload["dispositions"]
    assert review_payload["head_sha"] == full_payload["head_sha"]
    assert b'"previous_run_id"' not in review_bytes
    assert b'"previous_run_attempt"' not in review_bytes
    assert review_bytes.endswith(b"\n")
    audit_path = tmp_path / "primary-review-audit.json"
    audit_path.write_text(json.dumps({"verdict": "pass", "result": {"verdict": "pass", "findings": []}}))
    annotate = subprocess.run(
        [
            sys.executable, str(MODULE_PATH), "--annotate-primary-audit",
            "--audit-path", str(audit_path), "--previous-findings-path", str(full),
        ],
        cwd=ROOT, env=os.environ.copy(), capture_output=True, text=True, check=False,
    )
    assert annotate.returncode == 0, annotate.stderr
    relation = json.loads(audit_path.read_bytes())["finding_relation"]
    assert relation["previous_run_id"] == 35987744407
    assert relation["previous_run_attempt"] == 1


def test_review_previous_json_unavailable_writes_empty_findings(tmp_path):
    proc, full, review = _run_render_previous_cli(tmp_path, _projection_silo(tmp_path, None))
    assert proc.returncode == 0, proc.stderr
    review_payload = json.loads(review.read_bytes())
    assert review_payload == {
        "available": False, "detail": "silo-ledger-latest-absent", "findings": [], "dispositions": [],
    }
    assert set(review_payload) <= _GATE_HUB_PREVIOUS_ROUND_KEYS
    full_payload = json.loads(full.read_bytes())
    assert full_payload["available"] is False
    assert full_payload["detail"] == "silo-ledger-latest-absent"
    assert full_payload["findings"] == []
    assert "previous_run_attempt" not in review_payload


def test_review_projection_drops_extra_internal_metadata(tmp_path):
    previous = {
        "available": True, "detail": "", "head_sha": "a" * 40,
        "previous_run_id": 10, "previous_run_attempt": 3, "ledger_internal": {"kept": False},
        "findings": [{"id": "f", "severity": "major", "file": "a.py", "line": 1, "issue": "x"}],
    }
    full = tmp_path / "previous-findings.json"
    review = tmp_path / "previous-findings-review.json"
    AGG._CARRY.write_previous_context(previous, [], str(full), review_path=str(review))
    full_payload = json.loads(full.read_bytes())
    review_bytes = review.read_bytes()
    review_payload = json.loads(review_bytes)
    assert full_payload["previous_run_attempt"] == 3
    assert full_payload["ledger_internal"] == {"kept": False}
    assert set(review_payload) == _REVIEW_AVAILABLE_KEYS
    assert b"ledger_internal" not in review_bytes
    assert b'"previous_run_attempt"' not in review_bytes
    assert review_payload["findings"] == previous["findings"]


def test_review_previous_json_write_failure_leaves_no_partial(tmp_path, monkeypatch):
    _, _, objects = _previous_round_fixture_objects()
    review = tmp_path / "missing" / "previous-findings-review.json"
    with pytest.raises(OSError):
        _render_previous_round_fixture(tmp_path, monkeypatch, objects, review_path=review)
    assert not (tmp_path / "previous-findings.json").exists()
    assert not review.exists()
    assert [path.name for path in tmp_path.iterdir() if path.name.startswith(".")] == []


# The shared test module re-exports helpers defined here. Bind its imports
# after those definitions so either module can be collected first.
from test_gate_aggregator import (
    AGG,
    CONV,
    MODULE_PATH,
    ROOT,
    _cli_args,
    _gate_rerun,
    _string_values,
    _valid_scoped_primary_record,
)
