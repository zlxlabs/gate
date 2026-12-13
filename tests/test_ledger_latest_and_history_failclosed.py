import io
import json

from scripts import silo_store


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


def ledger(run, *, verdict="pass", detail=None):
    from test_review_ledger import _module, _preflight, _v2_audit

    audit = _v2_audit(verdict)
    audit["run_id"] = run
    entry = _module().build_entry(
        repository="zlxlabs/app", pr_number=7, run_id=run, run_attempt=1,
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
    silo_store._put_monotonic_ledger_latest(client, "bucket", "key", first, "123", str(terminal))
    silo_store._put_monotonic_ledger_latest(client, "bucket", "key", ledger(9), "123")
    silo_store._put_monotonic_ledger_latest(client, "bucket", "key", ledger(11, verdict="waived"), "123")
    terminal.write_text(json.dumps({"gate_result": "unavailable"}))
    silo_store._put_monotonic_ledger_latest(client, "bucket", "key", ledger(12, detail="inject-step-failed"), "123", str(terminal))
    assert client.data == first
    output = capsys.readouterr().out
    assert "reason=stale_run" in output
    assert "reason=unreviewed" in output
    assert "reason=unverified_history" in output


def test_latest_cas_conflict_never_rolls_back(capsys):
    client = MemoryS3()
    silo_store._put_monotonic_ledger_latest(client, "bucket", "key", ledger(10), "123")
    concurrent = ledger(12)
    client.conflict = concurrent
    silo_store._put_monotonic_ledger_latest(client, "bucket", "key", ledger(11), "123")
    assert client.data == concurrent
    assert "reason=stale_run" in capsys.readouterr().out


def test_corrupt_latest_and_input_are_never_overwritten():
    import pytest

    client = MemoryS3()
    for malformed in (b'[]', b'{}', b'{"run_id": 1, "run_attempt": true}', b'bad'):
        with pytest.raises((ValueError, IndexError)):
            silo_store._put_monotonic_ledger_latest(client, "bucket", "key", malformed, "123")
        client.data = malformed
        with pytest.raises((ValueError, IndexError)):
            silo_store._put_monotonic_ledger_latest(client, "bucket", "key", ledger(20), "123")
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
            return []
        def read(self):
            return b""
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
    client.put_object(Bucket="bucket", Key="key", Body=b"payload", IfMatch='"etag"')
    h = captured["headers"]
    signed = "host;if-match;x-amz-content-sha256;x-amz-date"
    canonical_headers = f'host:{h["Host"]}\nif-match:"etag"\nx-amz-content-sha256:{h["x-amz-content-sha256"]}\nx-amz-date:{h["x-amz-date"]}\n'
    request = f'PUT\n/bucket/key\n\n{canonical_headers}\n{signed}\n{hashlib.sha256(b"payload").hexdigest()}'
    date = h["x-amz-date"][:8]
    scope = f'{date}/{client.region}/s3/aws4_request'
    sign = lambda key, msg: hmac.new(key, msg.encode(), hashlib.sha256).digest()
    key = sign(sign(sign(sign(b"AWS4secret", date), client.region), "s3"), "aws4_request")
    to_sign = f'AWS4-HMAC-SHA256\n{h["x-amz-date"]}\n{scope}\n{hashlib.sha256(request.encode()).hexdigest()}'
    signature = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    assert h["Authorization"] == f'AWS4-HMAC-SHA256 Credential=access/{scope}, SignedHeaders={signed}, Signature={signature}'
