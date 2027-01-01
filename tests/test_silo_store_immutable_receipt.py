"""Regression coverage for immutable Silo receipts and signed conditional writes."""
import argparse
import hashlib
import hmac
from io import BytesIO
from unittest.mock import Mock

import pytest

from scripts import silo_store as silo


class MemoryS3:
    def __init__(self):
        self.objects = {}
        self.calls = []

    def put_object(self, *, Bucket, Key, Body, **kwargs):
        self.calls.append(kwargs)
        if Key in self.objects and kwargs.get("IfNoneMatch") == "*":
            raise silo.S3Error("PreconditionFailed", "exists", status=412)
        self.objects[Key] = Body

    def get_object(self, *, Bucket, Key):
        return {"Body": BytesIO(self.objects[Key])}


@pytest.mark.parametrize("command", ["put", "put-dir"])
def test_receipt_name_forces_conditional_write_without_flag(tmp_path, monkeypatch, capsys, command):
    client = MemoryS3()
    monkeypatch.setattr(silo, "connect", lambda: client)
    monkeypatch.setattr(silo, "bucket_name", lambda: "bucket")
    path = tmp_path / "receipt.json"
    original = b'{"reason":"original"}'
    path.write_bytes(original)
    args = argparse.Namespace(tier="d30", repo_id="123", name="gate-disposition-receipt-v3-example",
                              file=[str(path)], object_name=None, dir=str(tmp_path), empty="fail",
                              immutable_receipt=False)
    run = silo.cmd_put if command == "put" else silo.cmd_put_dir
    assert run(args) == 0
    key = next(iter(client.objects))
    assert client.calls == [{"IfNoneMatch": "*"}]
    path.write_bytes(b'{"reason":"different"}')
    with pytest.raises(SystemExit):
        run(args)
    assert "immutable artifact conflict" in capsys.readouterr().err
    assert client.calls == [{"IfNoneMatch": "*"}, {"IfNoneMatch": "*"}]
    assert client.objects[key] == original


@pytest.mark.parametrize("command", ["put", "put-dir"])
def test_archive_receipt_without_flag_is_still_conditional(tmp_path, monkeypatch, capsys, command):
    client = MemoryS3()
    put = Mock(wraps=client.put_object)
    monkeypatch.setattr(client, "put_object", put)
    monkeypatch.setattr(silo, "connect", lambda: client)
    monkeypatch.setattr(silo, "bucket_name", lambda: "bucket")
    name = f"gate-disposition-receipt-v3-{'a' * 64}-{'b' * 12}-{'c' * 12}"
    path = tmp_path / name
    payload = b'{"reason":"original"}'
    path.write_bytes(payload)
    source = ["--file", str(path)] if command == "put" else ["--dir", str(tmp_path)]
    args = [command, "--tier", "archive", "--repo-id", "123", "--name", name, *source]
    if command == "put":
        with pytest.raises(SystemExit) as rejected:
            silo.main([*args, "--object-name", "receipt.json"])
        assert rejected.value.code == silo.EXIT_ERROR
        put.assert_not_called()
    assert silo.main(args) == silo.EXIT_OK
    key = f"archive/123/{name}/{name}"
    put.assert_called_once_with(Bucket="bucket", Key=key, Body=payload, IfNoneMatch="*")
    changed = b'{"reason":"conflict"}'
    path.write_bytes(changed)
    with pytest.raises(SystemExit) as conflict:
        silo.main(args)
    assert conflict.value.code == silo.EXIT_ERROR
    assert f"immutable artifact conflict: {key}" in capsys.readouterr().err
    put.assert_called_with(Bucket="bucket", Key=key, Body=changed, IfNoneMatch="*")
    assert client.objects == {key: payload}


@pytest.mark.parametrize("payload", [b'not json', b'[]', b'null', b'\xff'])
def test_invalid_first_payload_never_reaches_s3(payload, capsys):
    client = MemoryS3()
    with pytest.raises(SystemExit):
        silo._put_immutable_receipt(client, "bucket", "key", payload)
    assert "invalid immutable receipt payload: key" in capsys.readouterr().err
    assert client.calls == []
    assert client.objects == {}


@pytest.mark.parametrize("incoming,kept", [(b'{"reason":"same","approver":"a"}', False),
                                           (b'{"reason":"same","approver":"b"}', True)])
def test_idempotent_publish_prints_key(incoming, kept, capsys):
    client = MemoryS3()
    original = b'{"reason":"same","approver":"a"}'
    client.objects["key"] = original
    silo._put_immutable_receipt(client, "bucket", "key", incoming)
    out = capsys.readouterr()
    assert out.out == "key\n"
    assert ("keeping the original" in out.err) is kept
    assert client.objects["key"] == original
    assert client.calls == [{"IfNoneMatch": "*"}]


def test_conditional_put_authorization_matches_independent_sigv4(monkeypatch):
    captured = {}

    class Response:
        status = 200
        def read(self):
            return b""

    class Connection:
        def __init__(self, host, port, timeout):
            pass
        def request(self, method, target, body, headers):
            captured.update(method=method, target=target, body=body, headers=headers)
        def getresponse(self):
            return Response()
        def close(self):
            pass

    monkeypatch.setattr(silo.http.client, "HTTPConnection", Connection)
    silo.S3Client("http://s3.example:9000", "ACCESS", "secret", "us-east-1").put_object(
        Bucket="bucket", Key="d30/123/receipt.json", Body=b'{"reason":"x"}', IfNoneMatch="*")
    headers = captured["headers"]
    assert headers["If-None-Match"] == "*"
    date = headers["x-amz-date"]
    digest = hashlib.sha256(captured["body"]).hexdigest()
    assert headers["x-amz-content-sha256"] == digest
    names = "host;if-none-match;x-amz-content-sha256;x-amz-date"
    canonical_headers = (f'host:{headers["Host"]}\nif-none-match:*\n'
                         f'x-amz-content-sha256:{digest}\nx-amz-date:{date}\n')
    canonical = f'{captured["method"]}\n{captured["target"]}\n\n{canonical_headers}\n{names}\n{digest}'
    scope = f'{date[:8]}/us-east-1/s3/aws4_request'
    string_to_sign = f'AWS4-HMAC-SHA256\n{date}\n{scope}\n{hashlib.sha256(canonical.encode()).hexdigest()}'
    key = b'AWS4secret'
    for part in (date[:8], 'us-east-1', 's3', 'aws4_request'):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    signature = hmac.new(key, string_to_sign.encode(), hashlib.sha256).hexdigest()
    expected = f'AWS4-HMAC-SHA256 Credential=ACCESS/{scope}, SignedHeaders={names}, Signature={signature}'
    assert headers["Authorization"] == expected
