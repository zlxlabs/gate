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


def ledger(run, *, verdict="pass", terminal="pass", detail=None):
    entry = {"repository_id": 1, "pr_number": 2, "run_id": run, "run_attempt": 1, "head_sha": "a" * 40,
             "review": {"verdict": verdict}, "gate_terminal_verdict": terminal,
             "primary_identity": {"repository_id": 1, "pr": 2, "run_id": run, "run_attempt": 1, "head_sha": "a" * 40}}
    if detail is not None:
        entry["finding_relation"] = {"history_status": "unknown", "history_detail": detail}
    return (json.dumps(entry) + "\n").encode()


def test_latest_conditional_create_stale_and_unreviewed(capsys):
    client = MemoryS3()
    first = ledger(10, detail="silo-ledger-latest-absent")
    silo_store._put_monotonic_ledger_latest(client, "bucket", "key", first)
    silo_store._put_monotonic_ledger_latest(client, "bucket", "key", ledger(9))
    silo_store._put_monotonic_ledger_latest(client, "bucket", "key", ledger(11, verdict="waived"))
    silo_store._put_monotonic_ledger_latest(client, "bucket", "key", ledger(12, terminal="unavailable", detail="inject-step-failed"))
    assert client.data == first
    output = capsys.readouterr().out
    assert "reason=stale_run" in output
    assert "reason=unreviewed" in output
    assert "reason=unverified_history" in output


def test_latest_cas_conflict_never_rolls_back(capsys):
    client = MemoryS3()
    silo_store._put_monotonic_ledger_latest(client, "bucket", "key", ledger(10))
    client.conflict = ledger(12)
    silo_store._put_monotonic_ledger_latest(client, "bucket", "key", ledger(11))
    assert client.data == ledger(12)
    assert "reason=stale_run" in capsys.readouterr().out
