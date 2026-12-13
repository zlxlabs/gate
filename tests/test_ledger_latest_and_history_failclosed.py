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
