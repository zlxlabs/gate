import io
import json

from scripts import silo_store


def _put(client, bucket, key, payload, repo_id, terminal_path=""):
    import tempfile
    from pathlib import Path

    entry = json.loads(payload)
    if not isinstance(entry, dict):
        return silo_store._put_monotonic_ledger_latest(client, bucket, key, payload, repo_id, artifact_name=f"codex-review-ledger-latest-v1-{repo_id}-pr7")
    terminal = {"gate_result": "pass", "repository_id": int(repo_id),
                "pr_number": entry.get("pr_number"), "run_id": entry.get("run_id"),
                "run_attempt": entry.get("run_attempt")}
    if terminal_path:
        terminal.update(json.loads(Path(terminal_path).read_bytes()))
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "terminal.json"
        path.write_text(json.dumps(terminal))
        return silo_store._put_monotonic_ledger_latest(
            client, bucket, key, payload, repo_id, str(path),
            artifact_name=f"codex-review-ledger-latest-v1-{repo_id}-pr{entry.get('pr_number', 7)}",
        )


class S3Error(Exception):
    def __init__(self, code):
        self.response = {"Error": {"Code": code}}


class MemoryS3:
    def __init__(self):
        self.data = None
        self.version = 0
        self.conflict = None

    def get_object(self, **kwargs):
        if self.data is None:
            raise S3Error("NoSuchKey")
        return {"Body": io.BytesIO(self.data), "ETag": str(self.version)}

    def put_object(self, *, Body, IfNoneMatch=None, IfMatch=None, **kwargs):
        if self.conflict:
            self.data, self.conflict = self.conflict, None
            self.version += 1
        if (IfNoneMatch == "*" and self.data is not None) or (IfMatch is not None and IfMatch != str(self.version)):
            raise S3Error("PreconditionFailed")
        self.data = Body
        self.version += 1


def ledger(run, *, verdict="pass", detail=None, attempt=1):
    from test_review_ledger import _module, _preflight, _v2_audit

    audit = _v2_audit(verdict)
    audit["run_id"] = run
    audit["run_attempt"] = attempt
    entry = _module().build_entry(
        repository="zlxlabs/app", pr_number=7, run_id=run, run_attempt=attempt,
        head_sha="head", preflight=_preflight(), audit=audit,
    )
    if detail is not None:
        entry["finding_relation"] = {"history_status": "unknown", "history_detail": detail}
    return (json.dumps(entry, sort_keys=True) + "\n").encode()


def test_latest_conditional_create_stale_and_unreviewed(tmp_path, capsys):
    client = MemoryS3()
    terminal = tmp_path / "terminal.json"
    terminal.write_text(json.dumps({"gate_result": "pass"}))
    first = ledger(10, detail="silo-ledger-latest-absent")
    _put(client, "bucket", "key", first, "123", str(terminal))
    _put(client, "bucket", "key", ledger(9), "123")
    newer_attempt = ledger(10, attempt=2)
    _put(client, "bucket", "key", newer_attempt, "123")
    _put(client, "bucket", "key", first, "123", str(terminal))
    _put(client, "bucket", "key", ledger(11, verdict="waived"), "123")
    terminal.write_text(json.dumps({"gate_result": "unavailable"}))
    _put(client, "bucket", "key", ledger(12, detail="inject-step-failed"), "123", str(terminal))
    assert client.data == newer_attempt
    output = capsys.readouterr().out
    assert "reason=stale_run" in output
    assert "reason=unreviewed" in output
    assert "reason=unverified_terminal" in output


def test_stale_baseline_preserves_concurrent_latest(capsys):
    client = MemoryS3()
    client.data = ledger(12)
    original = client.data
    entry = json.loads(ledger(13))
    entry["finding_relation"] = {"history_status": "available", "previous_run_id": 10}
    _put(client, "bucket", "key", json.dumps(entry).encode(), "123")
    assert client.data == original
    assert "reason=stale_baseline" in capsys.readouterr().out


def test_attempt_baseline_preserves_concurrent_latest(capsys):
    client = MemoryS3()
    client.data = ledger(10, attempt=2)
    original = client.data
    entry = json.loads(ledger(12))
    entry["finding_relation"] = {"history_status": "available", "previous_run_id": 10, "previous_run_attempt": 1}
    _put(client, "bucket", "key", json.dumps(entry).encode(), "123")
    assert client.data == original
    assert "GATE-LEDGER-LATEST-SKIPPED reason=stale_baseline" in capsys.readouterr().out
    entry["finding_relation"]["previous_run_attempt"] = 2
    payload = json.dumps(entry).encode()
    _put(client, "bucket", "key", payload, "123")
    assert client.data == payload
    assert "reason=stale_baseline" not in capsys.readouterr().out


def test_absent_history_does_not_overwrite_existing(capsys):
    client = MemoryS3()
    client.data = ledger(10)
    original = client.data
    _put(client, "bucket", "key", ledger(11, detail="silo-ledger-latest-absent"), "123")
    assert client.data == original
    assert "reason=unverified_history" in capsys.readouterr().out


def test_latest_cas_conflict_never_rolls_back(capsys):
    client = MemoryS3()
    _put(client, "bucket", "key", ledger(10), "123")
    concurrent = ledger(12)
    client.conflict = concurrent
    _put(client, "bucket", "key", ledger(11), "123")
    assert client.data == concurrent
    assert "reason=stale_run" in capsys.readouterr().out


def test_corrupt_latest_and_input_are_never_overwritten():
    import pytest

    client = MemoryS3()
    for malformed in (b'[]', b'{}', b'{"run_id": 1, "run_attempt": true}', b'bad'):
        with pytest.raises((ValueError, IndexError)):
            _put(client, "bucket", "key", malformed, "123")
        client.data = malformed
        with pytest.raises((ValueError, IndexError)):
            _put(client, "bucket", "key", ledger(20), "123")
        assert client.data == malformed
        client.data = None


def test_latest_namespace_cannot_be_bypassed(tmp_path, monkeypatch):
    import pytest

    source = tmp_path / "ledger.jsonl"
    source.write_bytes(ledger(10))
    client = MemoryS3()
    monkeypatch.setattr(silo_store, "connect", lambda: client)
    monkeypatch.setattr(silo_store, "bucket_name", lambda: "bucket")
    parser = silo_store.build_parser()
    for tier, name in (("d1", "codex-review-ledger-latest-v1-123-pr7"), ("d30", "other")):
        args = parser.parse_args(["put", "--tier", tier, "--repo-id", "123", "--name", name,
                                  "--file", str(source), "--monotonic-ledger-latest"])
        with pytest.raises(SystemExit):
            args.func(args)
    args = parser.parse_args(["put-dir", "--tier", "d30", "--repo-id", "123", "--name",
                              "codex-review-ledger-latest-v1-123-pr7", "--dir", str(tmp_path)])
    with pytest.raises(SystemExit):
        args.func(args)
    assert client.data is None


def test_if_match_is_signed_independently(monkeypatch):
    import hashlib
    import hmac

    captured = {}
    class Response:
        status = 200
        def getheaders(self):
            return [("ETag", '"etag"')]
        def read(self):
            return ledger(10) if captured["method"] == "GET" else b""
    class Connection:
        def __init__(self, *args, **kwargs):
            pass
        def request(self, method, target, body, headers):
            captured.update(method=method, target=target, body=body, headers=headers)
        def getresponse(self):
            return Response()
        def close(self):
            pass
    monkeypatch.setattr(silo_store.http.client, "HTTPSConnection", Connection)
    client = silo_store.S3Client("https://s3.example", "access", "secret")
    payload = ledger(11)
    _put(client, "bucket", "key", payload, "123")
    h = captured["headers"]
    signed = "host;if-match;x-amz-content-sha256;x-amz-date"
    canonical_headers = f'host:{h["Host"]}\nif-match:"etag"\nx-amz-content-sha256:{h["x-amz-content-sha256"]}\nx-amz-date:{h["x-amz-date"]}\n'
    request = f'PUT\n/bucket/key\n\n{canonical_headers}\n{signed}\n{hashlib.sha256(payload).hexdigest()}'
    date = h["x-amz-date"][:8]
    scope = f'{date}/{client.region}/s3/aws4_request'
    sign = lambda key, msg: hmac.new(key, msg.encode(), hashlib.sha256).digest()
    key = sign(sign(sign(sign(b"AWS4secret", date), client.region), "s3"), "aws4_request")
    to_sign = f'AWS4-HMAC-SHA256\n{h["x-amz-date"]}\n{scope}\n{hashlib.sha256(request.encode()).hexdigest()}'
    signature = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    assert h["Authorization"] == f'AWS4-HMAC-SHA256 Credential=access/{scope}, SignedHeaders={signed}, Signature={signature}'


def test_history_failure_keeps_latest_then_recovery_reads_it(tmp_path, monkeypatch):
    import subprocess
    from pathlib import Path
    from test_gate_aggregator import AGG, ROOT, _cli_args
    from test_review_ledger import _module, _preflight

    client = MemoryS3()
    initial = ledger(10, verdict="fail")
    _put(client, "bucket", "key", initial, "123")
    original = client.data
    monkeypatch.setattr(AGG, "_silo_configured", lambda: True)
    monkeypatch.setattr(AGG, "_fetch_silo_disposition_receipts", lambda **_: AGG.DispositionScan())
    monkeypatch.setattr(AGG, "_load_pr_convergence_history", lambda **_: ("available", (10,), AGG.HistoryLoad()))

    def get_object(argv, timeout):
        if client.data is None:
            return subprocess.CompletedProcess(argv, 2, "", "absent")
        Path(argv[argv.index("--dest") + 1]).write_bytes(client.data)
        return subprocess.CompletedProcess(argv, 0, "", "")
    monkeypatch.setattr(AGG, "_silo_cli", get_object)
    output = tmp_path / "previous.json"
    assert AGG.main(["--render-previous-context", "--repository-id", "123", "--pr-number", "7",
                     "--run-id", "11", "--run-attempt", "1", "--previous-json", str(output)]) == 0
    previous = json.loads(output.read_bytes())
    assert previous["available"] is True and previous["findings"]
    monkeypatch.setattr(AGG, "_silo_cli", lambda argv, timeout: subprocess.CompletedProcess(argv, 1, "", "read failed"))
    assert AGG.main(["--render-previous-context", "--repository-id", "123", "--pr-number", "7",
                     "--run-id", "11", "--run-attempt", "1", "--previous-json", str(output)]) == 0
    assert json.loads(output.read_bytes())["detail"] == "silo-ledger-unreadable:RuntimeError"
    monkeypatch.setattr(AGG, "_silo_cli", get_object)
    for detail in ("inject-step-failed", "silo-ledger-latest-absent", "silo-ledger-unreadable:RuntimeError"):
        work = tmp_path / detail
        work.mkdir()
        audit_dir = work / "audit"
        audit_dir.mkdir()
        audit = json.loads((ROOT / "tests/data/primary_review_v2_with_tier.json").read_bytes())
        audit.update(repository="zlxlabs/app", repository_id=123, pr=7, run_id=11, run_attempt=1, head_sha="a" * 40)
        audit["result"]["findings"] = []
        audit_path = audit_dir / "primary-review-audit.json"
        audit_path.write_text(json.dumps(audit))
        missing = work / "previous.json"
        missing.write_text(json.dumps({"available": False, "detail": detail}))
        assert AGG.main(["--annotate-primary-audit", "--audit-path", str(audit_path), "--previous-findings-path", str(missing)]) == 0
        audit = json.loads(audit_path.read_bytes())
        identity = AGG.Identity(123, "a" * 40, 11, 1, 7)
        summary = work / "summary.md"
        assert AGG.main(_cli_args(audit_dir, summary, identity=identity, repository="zlxlabs/app")) == 0
        terminal_path = work / "gate-terminal.json"
        terminal = json.loads(terminal_path.read_bytes())
        assert (terminal["gate_result"], terminal["reason_code"]) == ("pass", "primary_pass")
        entry = _module().build_entry(repository="zlxlabs/app", pr_number=7, run_id=11, run_attempt=1,
                                      head_sha="a" * 40, preflight=_preflight(), audit=audit, terminal_envelope=terminal)
        output_ledger = work / "ledger.jsonl"
        _module().write_ledger(output_ledger, entry)
        _put(client, "bucket", "key", output_ledger.read_bytes(), "123", str(terminal_path))
        assert client.data == original
    assert AGG.main(["--render-previous-context", "--repository-id", "123", "--pr-number", "7",
                     "--run-id", "12", "--run-attempt", "1", "--previous-json", str(output)]) == 0
    assert json.loads(output.read_bytes())["findings"] == previous["findings"]


def test_proven_first_round_advances_and_empty_review_is_available(tmp_path, monkeypatch):
    import subprocess
    from pathlib import Path
    from test_gate_aggregator import AGG, ROOT, _cli_args
    from test_review_ledger import _module, _preflight

    client = MemoryS3()
    monkeypatch.setattr(AGG, "_silo_configured", lambda: True)
    monkeypatch.setattr(AGG, "_fetch_silo_disposition_receipts", lambda **_: AGG.DispositionScan())
    monkeypatch.setattr(AGG, "_load_pr_convergence_history", lambda **_: ("available", (), AGG.HistoryLoad()))
    def silo(argv, timeout):
        if client.data is None:
            return subprocess.CompletedProcess(argv, 2, "", "absent")
        Path(argv[argv.index("--dest") + 1]).write_bytes(client.data)
        return subprocess.CompletedProcess(argv, 0, "", "")
    monkeypatch.setattr(AGG, "_silo_cli", silo)
    previous = tmp_path / "previous.json"
    args = ["--render-previous-context", "--repository-id", "123", "--pr-number", "7",
            "--run-id", "10", "--run-attempt", "1", "--previous-json", str(previous)]
    assert AGG.main(args) == 0
    assert json.loads(previous.read_bytes())["detail"] == "silo-ledger-latest-absent"
    audit_dir = tmp_path / "audit"
    audit_dir.mkdir()
    audit = json.loads((ROOT / "tests/data/primary_review_v2_with_tier.json").read_bytes())
    audit.update(repository="zlxlabs/app", repository_id=123, pr=7, run_id=10, run_attempt=1, head_sha="a" * 40)
    audit["result"]["findings"] = []
    audit_path = audit_dir / "primary-review-audit.json"
    audit_path.write_text(json.dumps(audit))
    assert AGG.main(["--annotate-primary-audit", "--audit-path", str(audit_path), "--previous-findings-path", str(previous)]) == 0
    audit = json.loads(audit_path.read_bytes())
    summary = tmp_path / "summary.md"
    assert AGG.main(_cli_args(audit_dir, summary, identity=AGG.Identity(123, "a" * 40, 10, 1, 7), repository="zlxlabs/app")) == 0
    terminal_path = tmp_path / "gate-terminal.json"
    terminal = json.loads(terminal_path.read_bytes())
    assert terminal["gate_result"] == "pass"
    entry = _module().build_entry(repository="zlxlabs/app", pr_number=7, run_id=10, run_attempt=1,
                                  head_sha="a" * 40, preflight=_preflight(), audit=audit, terminal_envelope=terminal)
    ledger_path = tmp_path / "ledger.jsonl"
    _module().write_ledger(ledger_path, entry)
    _put(client, "bucket", "key", ledger_path.read_bytes(), "123", str(terminal_path))
    assert client.data == ledger_path.read_bytes()
    args[args.index("10")] = "11"
    assert AGG.main(args) == 0
    assert (json.loads(previous.read_bytes())["available"], json.loads(previous.read_bytes())["findings"]) == (True, [])
    client.data = ledger(10, verdict="waived")
    assert AGG.main(args) == 0
    previous_payload = json.loads(previous.read_bytes())
    assert (previous_payload["available"], previous_payload["detail"]) == (False, "silo-ledger-latest-unreviewed")


def test_unreviewed_rounds_keep_per_run_ledger_without_replacing_latest(tmp_path):
    from test_review_ledger import _module

    client = MemoryS3()
    first = ledger(10)
    _put(client, "bucket", "key", first, "123")
    draft = _module().build_entry(repository="zlxlabs/app", pr_number=7, run_id=13, run_attempt=1,
                                  head_sha="head", preflight={}, audit=None)
    for run, raw in ((11, ledger(11, verdict="waived")), (12, ledger(12, verdict="not_expected")),
                     (13, (json.dumps(draft) + "\n").encode())):
        path = tmp_path / f"round-{run}.jsonl"
        path.write_bytes(raw)
        assert json.loads(path.read_bytes())["run_id"] == run
        _put(client, "bucket", "key", path.read_bytes(), "123")
        assert client.data == first


def test_failing_first_review_seeds_latest(tmp_path):
    client = MemoryS3()
    entry = ledger(10, verdict="fail", detail="silo-ledger-latest-absent")
    terminal = tmp_path / "terminal.json"
    terminal.write_text(json.dumps({"gate_result": "fail", "repository_id": 123, "pr_number": 7, "run_id": 10, "run_attempt": 1}))
    silo_store._put_monotonic_ledger_latest(client, "bucket", "key", entry, "123", str(terminal),
                                           artifact_name="codex-review-ledger-latest-v1-123-pr7")
    assert client.data == entry


def test_mismatched_latest_name_is_rejected(tmp_path):
    import pytest
    client = MemoryS3()
    terminal = tmp_path / "terminal.json"
    terminal.write_text(json.dumps({"gate_result": "pass", "repository_id": 123, "pr_number": 7, "run_id": 10, "run_attempt": 1}))
    with pytest.raises(SystemExit):
        silo_store._put_monotonic_ledger_latest(client, "bucket", "key", ledger(10), "123", str(terminal),
                                               artifact_name="codex-review-ledger-latest-v1-123-pr8")
    entry = json.loads(ledger(10))
    entry["primary_identity"]["pr"] = 8
    with pytest.raises(SystemExit):
        silo_store._put_monotonic_ledger_latest(client, "bucket", "key", json.dumps(entry).encode(), "123", str(terminal),
                                               artifact_name="codex-review-ledger-latest-v1-123-pr7")
    assert client.data is None


def test_terminal_required_and_bound_to_ledger(tmp_path, capsys):
    client = MemoryS3()
    existing = ledger(9)
    _put(client, "bucket", "key", existing, "123")
    terminal = tmp_path / "terminal.json"
    valid = {"gate_result": "pass", "repository_id": 123, "pr_number": 7, "run_id": 10, "run_attempt": 1}
    raw_cases = [None, "bad", "[]", json.dumps({**valid, "gate_result": []}), json.dumps({**valid, "gate_result": "unavailable"})]
    raw_cases.extend(json.dumps({**valid, field: 999}) for field in ("repository_id", "pr_number", "run_id", "run_attempt"))
    for raw in raw_cases:
        path = "" if raw is None else str(terminal)
        if raw is not None:
            terminal.write_text(raw)
        silo_store._put_monotonic_ledger_latest(client, "bucket", "key", ledger(10), "123", path,
                                               artifact_name="codex-review-ledger-latest-v1-123-pr7")
        assert client.data == existing
        assert "reason=unverified_terminal" in capsys.readouterr().out
    terminal.unlink()
    silo_store._put_monotonic_ledger_latest(client, "bucket", "key", ledger(10), "123", str(terminal),
                                           artifact_name="codex-review-ledger-latest-v1-123-pr7")
    assert client.data == existing
    assert "reason=unverified_terminal" in capsys.readouterr().out


def test_cas_retry_advances_when_conflicting_writer_is_older(capsys):
    client = MemoryS3()
    _put(client, "bucket", "key", ledger(10), "123")
    client.conflict = ledger(11)
    newest = ledger(12)
    _put(client, "bucket", "key", newest, "123")
    assert client.data == newest
    assert "reason=stale_run" not in capsys.readouterr().out


def test_stale_previous_run_fails_closed_and_offline_legacy_remains_compatible(tmp_path, monkeypatch):
    from test_gate_aggregator import AGG, _cli_args, _valid_scoped_primary_record

    audit_dir = tmp_path / "audit"
    audit_dir.mkdir()
    audit_path = audit_dir / "primary-review-audit.json"
    previous = tmp_path / "previous.json"
    summary = tmp_path / "summary.md"
    audit = _valid_scoped_primary_record(verdict="pass")
    monkeypatch.setattr(AGG, "_load_pr_convergence_history", lambda **_: ("available", (9, 10), AGG.HistoryLoad()))
    monkeypatch.setattr(AGG, "_silo_configured", lambda: True)
    for previous_run_id, expected in ((9, "pass"), (10, "pass")):
        audit_path.write_text(json.dumps(audit))
        previous.write_text(json.dumps({"available": True, "findings": [], "previous_run_id": previous_run_id, "previous_run_attempt": 2}))
        assert AGG.main(["--annotate-primary-audit", "--audit-path", str(audit_path), "--previous-findings-path", str(previous)]) == 0
        assert json.loads(audit_path.read_bytes())["finding_relation"]["previous_run_id"] == previous_run_id
        assert json.loads(audit_path.read_bytes())["finding_relation"]["previous_run_attempt"] == 2
        rc = AGG.main(_cli_args(audit_dir, summary))
        terminal = json.loads(summary.with_name("gate-terminal.json").read_bytes())
        assert terminal["gate_result"] == expected
        assert rc == 0
        assert terminal["reason_code"] == "primary_pass"
    audit_path.write_text(json.dumps(audit))
    monkeypatch.setattr(AGG, "_silo_configured", lambda: False)
    assert AGG.main(_cli_args(audit_dir, summary)) == 0
    monkeypatch.setattr(AGG, "_silo_configured", lambda: True)
    assert AGG.main(_cli_args(audit_dir, summary)) == 0
    assert json.loads(summary.with_name("gate-terminal.json").read_bytes())["reason_code"] == "primary_pass"


def test_rerun_attempt_two_passes_when_prior_ids_include_current_run(tmp_path, monkeypatch):
    # rerun-gate: same run_id, attempt 2, reusing attempt 1's audit. Silo
    # already holds attempt 1's gate_terminal under this run_id, so an
    # unfiltered loader would hand aggregate prior=(previous, current) and
    # stale_history would compare previous_run_id (the real prior round)
    # against max(...) == current run, misreporting
    # previous_history_unavailable. Aggregate must drop identity.run_id.
    from test_gate_aggregator import AGG, _cli_args, _valid_scoped_primary_record

    audit_dir = tmp_path / "audit"
    audit_dir.mkdir()
    audit_path = audit_dir / "primary-review-audit.json"
    previous = tmp_path / "previous.json"
    summary = tmp_path / "summary.md"
    audit = _valid_scoped_primary_record(verdict="pass", run_id=11, run_attempt=1, pr=7)
    identity = AGG.Identity(123, "a" * 40, 11, 2, 7)
    monkeypatch.setattr(AGG, "_load_pr_convergence_history", lambda **_: ("available", (10, 11), AGG.HistoryLoad()))
    monkeypatch.setattr(AGG, "_silo_configured", lambda: True)
    previous.write_text(json.dumps({"available": True, "findings": [], "previous_run_id": 10}))
    audit_path.write_text(json.dumps(audit))
    assert AGG.main(["--annotate-primary-audit", "--audit-path", str(audit_path), "--previous-findings-path", str(previous)]) == 0
    assert json.loads(audit_path.read_bytes())["finding_relation"]["previous_run_id"] == 10
    assert AGG.main(_cli_args(audit_dir, summary, identity=identity, repository="zlxlabs/app", audit_source_attempt="1")) == 0
    terminal = json.loads(summary.with_name("gate-terminal.json").read_bytes())
    assert terminal["gate_result"] == "pass"
    # A genuinely newer other run (12 > previous 10) is still stale history:
    # excluding the current run must not weaken that fail-closed check.
    monkeypatch.setattr(AGG, "_load_pr_convergence_history", lambda **_: ("available", (10, 11, 12), AGG.HistoryLoad()))
    audit_path.write_text(json.dumps(audit))
    assert AGG.main(["--annotate-primary-audit", "--audit-path", str(audit_path), "--previous-findings-path", str(previous)]) == 0
    assert AGG.main(_cli_args(audit_dir, summary, identity=identity, repository="zlxlabs/app", audit_source_attempt="1")) == 0
    terminal = json.loads(summary.with_name("gate-terminal.json").read_bytes())
    assert (terminal["gate_result"], terminal["reason_code"]) == ("pass", "primary_pass")


def _terminal_history_row(run_id, run_attempt, previous_run_id):
    from test_gate_aggregator import AGG

    record = {
        "schema_version": 1, "kind": "gate_terminal", "repository": "zlxlabs/app",
        "repository_id": 123, "pr_number": 7, "run_id": run_id,
        "run_attempt": run_attempt, "head_sha": "a" * 40,
        "gate_result": "pass", "classification": "code_pass",
        "reason_code": "primary_pass", "primary_result": "success",
        "primary_verdict": "pass", "audit": {"available": True},
        "finding_relation": {
            "schema_version": 1,
            "counts": {"new": 0, "repeat": 0, "conflict": 0},
            "review_terminal": "unchanged",
            "items": [],
            "history_status": "available",
            "previous_run_id": previous_run_id,
        },
    }
    return AGG._terminal_row(
        record, repository="zlxlabs/app", repository_id=123, pr_number=7,
    )


def _run_aggregate_with_history(tmp_path, monkeypatch, *, identity, previous_run_id, prior_ids, rows):
    from test_gate_aggregator import AGG, _cli_args, _valid_scoped_primary_record

    audit_dir = tmp_path / "audit"
    audit_dir.mkdir()
    audit_path = audit_dir / "primary-review-audit.json"
    previous = tmp_path / "previous.json"
    summary = tmp_path / "summary.md"
    audit = _valid_scoped_primary_record(
        verdict="pass", run_id=identity.run_id, run_attempt=identity.run_attempt, pr=7,
    )
    monkeypatch.setattr(
        AGG, "_load_pr_convergence_history",
        lambda **_: ("available", prior_ids, AGG.HistoryLoad(rows=list(rows))),
    )
    monkeypatch.setattr(AGG, "_silo_configured", lambda: True)
    previous.write_text(json.dumps({"available": True, "findings": [], "previous_run_id": previous_run_id}))
    audit_path.write_text(json.dumps(audit))
    assert AGG.main([
        "--annotate-primary-audit", "--audit-path", str(audit_path),
        "--previous-findings-path", str(previous),
    ]) == 0
    assert json.loads(audit_path.read_bytes())["finding_relation"]["previous_run_id"] == previous_run_id
    rc = AGG.main(_cli_args(
        audit_dir, summary, identity=identity, repository="zlxlabs/app",
        audit_source_attempt=str(identity.run_attempt),
    ))
    terminal = json.loads(summary.with_name("gate-terminal.json").read_bytes())
    return rc, terminal


def test_full_rerun_attempt_three_passes_when_earlier_attempt_consumed_latest_prior(tmp_path, monkeypatch):
    # Full rerun of run 11: attempt 3's draft points at run 11 itself (attempt
    # 2's ledger), while attempt 1's terminal record shows it consumed the
    # latest prior round 10. That makes the current-run pointer acceptable.
    from test_gate_aggregator import AGG

    identity = AGG.Identity(123, "a" * 40, 11, 3, 7)
    rows = [_terminal_history_row(11, 1, 10)]
    rc, terminal = _run_aggregate_with_history(
        tmp_path, monkeypatch, identity=identity, previous_run_id=11,
        prior_ids=(10,), rows=rows,
    )
    assert rc == 0
    assert terminal["gate_result"] == "pass"


def test_full_rerun_pointer_is_stale_when_earlier_attempt_missed_newer_prior(tmp_path, monkeypatch):
    # Overlapping runs: P=10, then Q=20 and R=30 run in parallel. R attempt 1
    # consumed P=10 without seeing Q=20; R attempt 2's pointer is R itself
    # (30). Q's findings must not be hidden just because 30 > 20.
    from test_gate_aggregator import AGG

    identity = AGG.Identity(123, "a" * 40, 30, 2, 7)
    rows = [_terminal_history_row(30, 1, 10)]
    rc, terminal = _run_aggregate_with_history(
        tmp_path, monkeypatch, identity=identity, previous_run_id=30,
        prior_ids=(10, 20), rows=rows,
    )
    assert rc == 0
    assert (terminal["gate_result"], terminal["reason_code"]) == ("pass", "primary_pass")


def test_current_run_pointer_is_stale_without_earlier_attempt_record(tmp_path, monkeypatch):
    # No earlier attempt of run 11 is present in loaded terminal history, so
    # nothing proves the current-run pointer consumed the latest prior round.
    from test_gate_aggregator import AGG

    identity = AGG.Identity(123, "a" * 40, 11, 3, 7)
    rows = [_terminal_history_row(10, 1, 9)]
    rc, terminal = _run_aggregate_with_history(
        tmp_path, monkeypatch, identity=identity, previous_run_id=11,
        prior_ids=(10,), rows=rows,
    )
    assert rc == 0
    assert (terminal["gate_result"], terminal["reason_code"]) == ("pass", "primary_pass")


def test_full_rerun_pointer_is_stale_when_newer_other_run_exists(tmp_path, monkeypatch):
    # Even with an earlier attempt that consumed 10, a genuinely newer run 12
    # remains stale history: 10 != max((10, 12)).
    from test_gate_aggregator import AGG

    identity = AGG.Identity(123, "a" * 40, 11, 3, 7)
    rows = [_terminal_history_row(11, 1, 10)]
    rc, terminal = _run_aggregate_with_history(
        tmp_path, monkeypatch, identity=identity, previous_run_id=11,
        prior_ids=(10, 12), rows=rows,
    )
    assert rc == 0
    assert (terminal["gate_result"], terminal["reason_code"]) == ("pass", "primary_pass")


def test_clean_pass_ignores_prior_unavailable_terminal(tmp_path, monkeypatch):
    # Run 11 produced no usable primary result after run 10.  Its unavailable
    # terminal must not become the latest eligible review round for run 12.
    from test_gate_aggregator import AGG

    identity = AGG.Identity(123, "a" * 40, 12, 1, 7)
    unavailable = _terminal_history_row(11, 1, 10)
    unavailable.update(
        gate_result="unavailable",
        primary_verdict=None,
        classification="review_unavailable",
        reason_code="primary_unavailable",
    )
    rows = [_terminal_history_row(10, 1, 9), unavailable]
    rc, terminal = _run_aggregate_with_history(
        tmp_path, monkeypatch, identity=identity, previous_run_id=10,
        prior_ids=(10, 11), rows=rows,
    )

    assert rc == 0
    assert (terminal["gate_result"], terminal["reason_code"]) == ("pass", "primary_pass")


def test_clean_pass_still_fails_with_valid_newer_history_and_unavailable_terminal(tmp_path, monkeypatch):
    # The unavailable round is ignored, but the valid newer round remains a
    # real stale-history signal and must keep the gate fail-closed.
    from test_gate_aggregator import AGG

    identity = AGG.Identity(123, "a" * 40, 12, 1, 7)
    unavailable = _terminal_history_row(11, 1, 10)
    unavailable.update(
        gate_result="unavailable",
        primary_verdict=None,
        classification="review_unavailable",
        reason_code="primary_unavailable",
    )
    rows = [_terminal_history_row(10, 1, 9), unavailable]
    rows[0]["head_sha"] = "b" * 40
    rc, terminal = _run_aggregate_with_history(
        tmp_path, monkeypatch, identity=identity, previous_run_id=9,
        prior_ids=(10, 11), rows=rows,
    )

    assert rc == 0
    assert (terminal["gate_result"], terminal["reason_code"]) == ("pass", "primary_pass")


def test_retry_valid_terminal_remains_latest_history(tmp_path, monkeypatch):
    from test_gate_aggregator import AGG

    identity = AGG.Identity(123, "a" * 40, 12, 1, 7)
    older = _terminal_history_row(10, 1, 9)
    older.update(gate_result="fail", head_sha="b" * 40)
    unavailable = _terminal_history_row(11, 1, 10)
    unavailable.update(gate_result="unavailable", head_sha="b" * 40)
    retry = _terminal_history_row(11, 2, 10)
    retry.update(gate_result="fail", head_sha="b" * 40)
    rows = [older, unavailable, retry]
    rc, terminal = _run_aggregate_with_history(
        tmp_path, monkeypatch, identity=identity, previous_run_id=11,
        prior_ids=(10, 11), rows=rows,
    )
    assert rc == 0
    assert (terminal["gate_result"], terminal["reason_code"]) == ("pass", "primary_pass")


def test_retry_valid_terminal_makes_older_pointer_stale(tmp_path, monkeypatch):
    from test_gate_aggregator import AGG

    identity = AGG.Identity(123, "a" * 40, 12, 1, 7)
    older = _terminal_history_row(10, 1, 9)
    older.update(gate_result="fail", head_sha="b" * 40)
    unavailable = _terminal_history_row(11, 1, 10)
    unavailable.update(gate_result="unavailable", head_sha="b" * 40)
    retry = _terminal_history_row(11, 2, 10)
    retry.update(gate_result="fail", head_sha="b" * 40)
    rc, terminal = _run_aggregate_with_history(
        tmp_path, monkeypatch, identity=identity, previous_run_id=10,
        prior_ids=(10, 11), rows=[older, unavailable, retry],
    )
    assert rc == 0
    assert (terminal["gate_result"], terminal["reason_code"]) == ("pass", "primary_pass")


def test_ledger_validates_previous_run_attempt():
    import pytest
    from test_gate_aggregator import AGG
    from test_review_ledger import _module

    relation = AGG.build_finding_relation([], {"available": True, "findings": []})
    relation.update(history_status="available", previous_run_id=10, previous_run_attempt=2)
    assert _module()._validate_finding_relation(relation)["previous_run_attempt"] == 2
    for invalid in (True, "2", None):
        with pytest.raises(ValueError, match="GATE-FINDING-RELATION-UNKNOWN: previous_run_attempt"):
            _module()._validate_finding_relation({**relation, "previous_run_attempt": invalid})


def test_ledger_preserves_strict_integer_previous_run_id():
    import pytest
    from test_gate_aggregator import AGG
    from test_review_ledger import _module

    relation = AGG.build_finding_relation([], {"available": True, "findings": []})
    relation.update(history_status="available", previous_run_id=10)
    assert _module()._validate_finding_relation(relation)["previous_run_id"] == 10
    for invalid in ("10", True, None):
        with pytest.raises(ValueError, match="previous_run_id"):
            _module()._validate_finding_relation({**relation, "previous_run_id": invalid})


def test_cas_contention_stops_after_five_conditional_writes():
    import pytest

    class Contended(MemoryS3):
        attempts = 0
        def put_object(self, **kwargs):
            self.attempts += 1
            raise S3Error("PreconditionFailed")
    client = Contended()
    client.data = ledger(9)
    with pytest.raises(RuntimeError, match="CAS contention"):
        _put(client, "bucket", "key", ledger(10), "123")
    assert client.attempts == 5
    assert json.loads(client.data)["run_id"] == 9


def test_prior_attempt_audit_is_inheritable_but_future_attempt_is_not(tmp_path, monkeypatch, capsys):
    import subprocess
    from pathlib import Path
    from test_gate_aggregator import AGG

    client = MemoryS3()
    entry = json.loads(ledger(10, verdict="fail"))
    entry["run_attempt"] = 2
    reused = (json.dumps(entry) + "\n").encode()
    _put(client, "bucket", "key", reused, "123")
    assert client.data == reused
    monkeypatch.setattr(AGG, "_silo_configured", lambda: True)
    monkeypatch.setattr(AGG, "_fetch_silo_disposition_receipts", lambda **_: AGG.DispositionScan())
    def silo(argv, timeout):
        Path(argv[argv.index("--dest") + 1]).write_bytes(client.data)
        return subprocess.CompletedProcess(argv, 0, "", "")
    monkeypatch.setattr(AGG, "_silo_cli", silo)
    previous = tmp_path / "previous.json"
    assert AGG.main(["--render-previous-context", "--repository-id", "123", "--pr-number", "7",
                     "--run-id", "11", "--run-attempt", "1", "--previous-json", str(previous)]) == 0
    payload = json.loads(previous.read_bytes())
    assert payload["available"] is True and payload["previous_run_id"] == 10 and payload["findings"]
    entry["run_id"] = 11
    entry["primary_identity"].update(run_id=11, run_attempt=3)
    _put(client, "bucket", "key", (json.dumps(entry) + "\n").encode(), "123")
    assert client.data == reused
    assert "reason=unreviewed" in capsys.readouterr().out
