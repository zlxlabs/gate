"""Contracts for the primary failure/timeout diagnostics handoff."""

import base64
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest
import yaml


REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "gate-v2.yml"
DIAGNOSTICS_DIR = "${{ runner.temp }}/primary-review-diagnostics"


def _primary_steps():
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["primary"]["steps"]


def test_primary_writes_restricted_manifest_before_diagnostics_upload():
    steps = _primary_steps()
    indexes = {step.get("name"): i for i, step in enumerate(steps)}
    manifest_index = indexes["Write primary review diagnostics manifest"]
    audit_index = indexes["Upload canonical primary audit"]
    upload_index = indexes["Upload primary review diagnostics"]
    manifest, upload = steps[manifest_index], steps[upload_index]
    assert manifest_index < audit_index < upload_index
    assert manifest["if"] == "always()"
    assert manifest["continue-on-error"] is True
    assert manifest["shell"] == "bash"
    assert manifest["env"]["DIAGNOSTICS_DIR"] == "${{ runner.temp }}/primary-review-diagnostics"
    assert manifest["env"]["RUN_ATTEMPT"] == "${{ github.run_attempt }}"
    run = manifest["run"]
    for field in ("directory_exists", "file_count", "other_file_count", '"name"', '"bytes"', '"mtime"'):
        assert field in run
    assert "attempt-[0-9]+" in run and "raw-output" in run
    assert "::warning::" in run
    assert not any(token in run for token in ("cat ", "read_bytes", "read_text(", "response_body"))
    assert upload["if"] == "always()"
    assert "uses" not in upload
    # 反转（design A/E，gate#339 反例）：诊断上传是记账区——失败只告警 + 补传登记，
    # 不再改 primary 结论；旧行为（「记账失败必须变红」）由本断言反转锁死。
    assert upload["continue-on-error"] is True
    assert "GATE-ARCHIVE-DEFERRED kind=primary-diagnostics" in upload["run"]
    assert upload["env"]["DIAGNOSTICS_DIR"] == DIAGNOSTICS_DIR
    assert "--tier d3" in upload["run"]
    assert "--empty skip" in upload["run"]
    assert "$SILO_EXEC" in upload["run"]


def _manifest_program():
    step = next(
        step for step in _primary_steps()
        if step.get("name") == "Write primary review diagnostics manifest"
    )
    run_script = step["run"]
    assert "<<'PY'\n" in run_script and "\nPY\n" in run_script
    return run_script.split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]


def _run_manifest(program, diagnostics_dir, attempt):
    subprocess.run([sys.executable, "-c", program, str(diagnostics_dir), str(attempt)], check=True)
    return json.loads((diagnostics_dir / "manifest.json").read_text(encoding="utf-8"))


# Consumer contract: gate-hub/patrol/review_effectiveness_sources.py strips archive/ before matching.
RAW_KEY = re.compile(
    r"(?P<repo_id>\d+)/primary-review-raw-evidence-v1-(?P<key_repo_id>\d+)-"
    r"(?P<head>[0-9a-f]{40})-(?P<run>\d+)-(?P<attempt>\d+)/[^/]+/"
    r"attempts/attempt-(?P<reviewer>[A-Za-z0-9._-]+)/final-result\.json$"
)


@pytest.mark.parametrize("mode", ["success", "metadata-only", "token", "tampered", "put-failure", "occupied", "local-collision"])
def test_primary_raw_evidence_archive_preserves_one_invocation_and_source(tmp_path, mode):
    repo_id, head, run_id, attempt = "1326603956", "a" * 40, "32446501755", "1"
    artifact_name = f"primary-review-raw-evidence-v1-{repo_id}-{head}-{run_id}-{attempt}"
    substitutions = {
        "${{ github.repository_id }}": repo_id,
        "${{ github.event.pull_request.head.sha }}": head,
        "${{ github.run_id }}": run_id,
        "${{ github.run_attempt }}": attempt,
    }
    steps = _primary_steps()
    prepare = next(step for step in steps if step.get("name") == "Prepare unique primary raw evidence directory")
    upload = next(step for step in steps if step.get("name") == "Archive raw primary review evidence permanently")
    persistent_root = tmp_path / "persistent-evidence"
    persistent_root.mkdir()
    neighbor = persistent_root / f"primary-review-raw-evidence-v1-{repo_id}-{head}-{run_id}-2"
    neighbor.mkdir()
    (neighbor / "sentinel.bin").write_bytes(b"neighbor invocation")
    github_env = tmp_path / "github-env"
    github_env.write_text("", encoding="utf-8")
    intended_root = persistent_root / artifact_name
    if mode == "local-collision":
        intended_root.mkdir()
        (intended_root / "original.json").write_bytes(b"keep existing invocation")

    prepare_env = {
        "PATH": os.environ["PATH"],
        "REVIEW_EVIDENCE_ROOT": str(persistent_root),
        "GITHUB_ENV": str(github_env),
    }
    for key, value in prepare["env"].items():
        for expression, replacement in substitutions.items():
            value = value.replace(expression, replacement)
        prepare_env[key] = value
    prepare_run = prepare["run"]
    for expression, replacement in substitutions.items():
        prepare_run = prepare_run.replace(expression, replacement)
    prepared = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", prepare_run],
        cwd=tmp_path,
        env=prepare_env,
        check=False,
        capture_output=True,
        text=True,
    )
    if mode == "local-collision":
        assert prepared.returncode != 0
        assert "refusing to reuse" in prepared.stderr
        assert (intended_root / "original.json").read_bytes() == b"keep existing invocation"
        assert github_env.read_text(encoding="utf-8") == ""
        return
    assert prepared.returncode == 0, prepared.stderr
    exported = dict(line.split("=", 1) for line in github_env.read_text().splitlines())
    evidence_root = Path(exported["REVIEW_EVIDENCE_ROOT"])
    assert evidence_root == intended_root == Path(exported["PRIMARY_RAW_EVIDENCE_DIR"])
    metadata = json.loads((evidence_root / "invocation.json").read_bytes())
    assert metadata == {
        "schema_version": 1,
        "repository_id": repo_id,
        "head_sha": head,
        "run_id": run_id,
        "run_attempt": attempt,
    }
    output_dir = evidence_root / "review-primary-fixture"
    if mode != "metadata-only":
        output_dir.mkdir()
        if mode == "token":
            raw_payload = b"@@ -10,7 +10,7 @@ token: synthetic-owner-token-abcdefghijklmnop123456\n"
        else:
            raw_payload = b"producer bytes\n"
        (output_dir / "provider-raw.bin").write_bytes(raw_payload)
    sidecars = {}
    if mode in {"success", "tampered"}:
        for i in range(32):
            (output_dir / f"trace-{i:02}.txt").write_text(f"sample {i}\n", encoding="utf-8")
        for reviewer in ("codex", "sol-4.6_test"):
            path = f"review-primary-{reviewer}/attempts/attempt-{reviewer}/final-result.json"
            sidecars[path] = json.dumps({"reviewer": reviewer}).encode()
            target = evidence_root / path
            target.parent.mkdir(parents=True)
            target.write_bytes(sidecars[path])
    original_files = {
        path.relative_to(evidence_root).as_posix(): path.read_bytes()
        for path in evidence_root.rglob("*") if path.is_file()
    }

    wrapper = tmp_path / "silo_store_fake.py"
    wrapper.write_text('''import base64, io, json, os, sys
from pathlib import Path
sys.path.insert(0, os.environ["REPO_ROOT"])
from scripts import silo_store as store
state_path = Path(os.environ["FAKE_SILO_STATE"])
state = json.loads(state_path.read_text())
class Client:
 def list_objects_v2(self, Bucket, Prefix="", **kwargs):
  state["calls"].append(["LIST", Prefix])
  return {"Contents": [{"Key": k} for k in state["objects"] if k.startswith(Prefix)], "IsTruncated": False}
 def put_object(self, Bucket, Key, Body):
  state["calls"].append(["PUT", Key])
  if os.environ.get("FAKE_SILO_FAIL_PUT") == "1": raise RuntimeError("injected PUT failure")
  state["objects"][Key] = base64.b64encode(Body).decode()
 def get_object(self, Bucket, Key):
  state["calls"].append(["GET", Key])
  payload = base64.b64decode(state["objects"][Key])
  if os.environ["FAKE_SILO_MODE"] == "tampered" and Key.endswith("/attempt-codex/final-result.json"):
   if sum(method == "LIST" for method, _ in state["calls"]) == 2:
    payload = b"X" + payload[1:]
  return {"Body": io.BytesIO(payload)}
store.connect = Client
try: rc = store.main()
except SystemExit as err: rc = int(err.code or 0)
finally: state_path.write_text(json.dumps(state))
sys.exit(rc)
''', encoding="utf-8")
    source_checkout = tmp_path / "_gate-silo-src" / "scripts"
    source_checkout.mkdir(parents=True)
    for name in ("scrub_outbound.py", "pack_raw_evidence.py"):
        (source_checkout / name).write_bytes((REPO_ROOT / "scripts" / name).read_bytes())
    prefix = f"archive/{repo_id}/{artifact_name}/"
    initial_objects = {}
    if mode == "occupied":
        initial_objects[prefix + "existing.json"] = base64.b64encode(b"keep archived object").decode()
    state = tmp_path / "silo-state.json"
    state.write_text(json.dumps({"objects": initial_objects, "calls": []}), encoding="utf-8")

    upload_env = {key: value for key, value in upload.get("env", {}).items()}
    for key, value in upload_env.items():
        for expression, replacement in substitutions.items():
            upload_env[key] = value.replace(expression, replacement)
            value = upload_env[key]
    upload_run = upload["run"]
    for expression, replacement in substitutions.items():
        upload_run = upload_run.replace(expression, replacement)
    upload_env.update({
        "PATH": os.environ["PATH"],
        "PRIMARY_RAW_EVIDENCE_DIR": str(evidence_root),
        "RUNNER_TEMP": str(tmp_path),
        "SILO_EXEC": str(REPO_ROOT / "scripts/silo_exec.sh"),
        "SILO_STORE": str(wrapper),
        "REPO_ROOT": str(REPO_ROOT),
        "FAKE_SILO_STATE": str(state),
        "FAKE_SILO_MODE": mode,
        "FAKE_SILO_FAIL_PUT": "1" if mode == "put-failure" else "0",
        "AWS_ACCESS_KEY_ID": "test",
    })
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", upload_run],
        cwd=tmp_path,
        env=os.environ | upload_env,
        check=False,
        capture_output=True,
        text=True,
    )
    saved = json.loads(state.read_text(encoding="utf-8"))
    assert (result.returncode == 0) is (mode in {"success", "metadata-only", "token"}), result.stderr + result.stdout
    # 回读逐文件一致后，步骤删掉本次独占目录；失败路径（上传没成功）必须原样保留。
    if mode in {"success", "metadata-only", "token"}:
        assert not evidence_root.exists(), "verified archive removes this run's host copy"
    else:
        assert {path.relative_to(evidence_root).as_posix(): path.read_bytes() for path in evidence_root.rglob("*") if path.is_file()} == original_files
    puts = {key for method, key in saved["calls"] if method == "PUT"}
    gets = {key for method, key in saved["calls"] if method == "GET"}
    objects = {key: base64.b64decode(value) for key, value in saved["objects"].items()}
    if mode in {"success", "metadata-only", "token", "tampered"}:
        import importlib.util as _ilu
        _spec = _ilu.spec_from_file_location("_diag_scrub", REPO_ROOT / "scripts" / "scrub_outbound.py")
        _mod = _ilu.module_from_spec(_spec)
        _spec.loader.exec_module(_mod)
        expected_uploads = {
            relative: _mod.scrub_outbound_text(payload.decode("utf-8"), runtime_values={})[0].encode("utf-8")
            for relative, payload in original_files.items()
        }
        archive_bytes = objects[prefix + "raw-evidence.tar.gz"]
        expected_objects = {"raw-evidence.tar.gz": archive_bytes, **sidecars}
        expected_keys = {prefix + relative for relative in expected_objects} | {prefix + "archive-manifest-v1.json"}
        assert set(objects) == expected_keys
        assert puts == gets == expected_keys
        assert all(objects[prefix + relative] == payload for relative, payload in sidecars.items())
        patrol_keys = {key for key in objects if RAW_KEY.fullmatch(key.removeprefix("archive/"))}
        assert patrol_keys == {prefix + relative for relative in sidecars}
        if mode in {"success", "tampered"}:
            assert len(original_files) > 30 and len(objects) == 4 and len(patrol_keys) == 2
        with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as archive:
            archived = {member.name: archive.extractfile(member).read() for member in archive}
        assert archived == expected_uploads
        if mode == "tampered":
            assert "::error::REVIEW-EVIDENCE-SELF-CLEAN-MISMATCH" in result.stderr
            assert "sidecar bytes differ" in result.stderr
        if mode == "token":
            assert "raw-evidence-scrubbed categories=TOKEN" in result.stdout
            assert b"[REDACTED:TOKEN]" in archived["review-primary-fixture/provider-raw.bin"]
            assert b"synthetic-owner-token" not in archived["review-primary-fixture/provider-raw.bin"]
        else:
            assert "raw-evidence-scrubbed categories=none" in result.stdout
        manifest = json.loads(objects[prefix + "archive-manifest-v1.json"])
        assert manifest == {
            "schema_version": 1,
            "repository_id": repo_id,
            "artifact_name": artifact_name,
            "files": [
                {"path": relative, "bytes": len(payload), "sha256": hashlib.sha256(payload).hexdigest()}
                for relative, payload in sorted(expected_objects.items())
            ],
        }
        assert not any("sentinel.bin" in key for key in objects)
    else:
        assert b"synthetic-owner-token" not in (result.stdout + result.stderr).encode("utf-8", errors="ignore")
        assert not gets
        if mode == "occupied":
            assert not puts
        if mode == "put-failure":
            assert "Silo archive PUT/GET failed" in result.stderr
        elif mode == "occupied":
            assert "already exists; refusing to overwrite" in result.stderr
            assert objects == {prefix + "existing.json": b"keep archived object"}


def test_manifest_producer_emits_absent_empty_and_populated_payloads(tmp_path):
    program = _manifest_program()
    for name, attempt in (("absent", 4), ("empty", 5), ("populated", 6)):
        diagnostics_dir = tmp_path / name
        expected_files = []
        if name != "absent":
            diagnostics_dir.mkdir()
        if name == "populated":
            raw_output = diagnostics_dir / "attempt-01-codex-sub-raw-output.txt"
            raw_output.write_bytes(b"{}")
            (diagnostics_dir / "unexpected-provider.stderr").write_text("provider secret", encoding="utf-8")
            expected_files = [{"name": raw_output.name, "bytes": 2, "mtime": raw_output.stat().st_mtime}]
        manifest = _run_manifest(program, diagnostics_dir, attempt)
        assert manifest == {
            "schema_version": 1,
            "attempt": attempt,
            "directory_exists": name != "absent",
            "file_count": len(expected_files),
            "other_file_count": int(name == "populated"),
            "files": expected_files,
        }


def test_archive_workflow_shell_preserves_diagnostics_at_silo_boundary(tmp_path):
    repo_id, head, run_id, attempt = "1326603956", "a" * 40, "32446501755", "1"
    state, wrapper = tmp_path / "silo.json", tmp_path / "silo_store_fake.py"
    wrapper.write_text('''import base64, io, json, os, sys
from pathlib import Path
sys.path.insert(0, os.environ["REPO_ROOT"])
from scripts import silo_store as store
path = Path(os.environ["FAKE_SILO_STATE"])
state = json.loads(path.read_text()) if path.exists() else {"objects": {}, "calls": []}
state.setdefault("argv", []).append(sys.argv[1:])
class Client:
 def list_objects_v2(self, Bucket, Prefix="", **kwargs):
  return {"Contents": [{"Key": k} for k in state["objects"] if k.startswith(Prefix)], "IsTruncated": False}
 def put_object(self, Bucket, Key, Body):
  state["calls"].append(["PUT", Key]); state["objects"][Key] = base64.b64encode(Body).decode()
 def get_object(self, Bucket, Key):
  state["calls"].append(["GET", Key]); return {"Body": io.BytesIO(base64.b64decode(state["objects"][Key]))}
store.connect = Client
try: rc = store.main()
finally: path.write_text(json.dumps(state))
sys.exit(rc)
''', encoding="utf-8")
    primary = tmp_path / "artifacts" / "primary"
    primary.mkdir(parents=True)
    raw = primary / "attempt-1-codex-sub-raw-output.txt"
    raw.write_bytes(b"provider raw\n\xff")
    (primary / "unexpected-provider.stderr").write_bytes(b"opaque\x00diagnostic")
    _run_manifest(_manifest_program(), primary, 1)

    jobs = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    steps = jobs["primary"]["steps"]

    sources = [
        ("Archive primary review diagnostics permanently", primary, "DIAGNOSTICS_DIR", f"primary-review-diagnostics-v2-{repo_id}-{head}-{run_id}-{attempt}"),
    ]
    expected = {}
    for label, source, variable, name in sources:
        step = next(step for step in steps if step.get("name") == label)
        env = {**os.environ, **step.get("env", {}), "ARTIFACT_NAME": name, variable: str(source),
               "RUNNER_TEMP": str(tmp_path), "SILO_STORE": str(wrapper), "SILO_EXEC": str(REPO_ROOT / "scripts/silo_exec.sh"),
               "REPO_ROOT": str(REPO_ROOT), "FAKE_SILO_STATE": str(state), "AWS_ACCESS_KEY_ID": "test"}
        script = step["run"].replace("${{ github.repository_id }}", repo_id).replace("${{ github.event.pull_request.head.sha }}", head).replace("${{ github.run_id }}", run_id).replace("${{ github.run_attempt }}", attempt)
        subprocess.run(["bash", "-euo", "pipefail", "-c", script], env=env, check=True, capture_output=True)
        prefix = f"archive/{repo_id}/{name}/"
        files = [source] if source.is_file() else [path for path in source.rglob("*") if path.is_file()]
        expected.update({prefix + (path.name if source.is_file() else path.relative_to(source).as_posix()): path.read_bytes() for path in files})
        if source.is_dir():
            expected[prefix + "archive-manifest-v1.json"] = None

    saved = json.loads(state.read_text())
    objects = {key: base64.b64decode(body) for key, body in saved["objects"].items()}
    assert set(objects) == set(expected)
    for key, payload in expected.items():
        if payload is not None:
            assert objects[key] == payload
    puts = {key for method, key in saved["calls"] if method == "PUT"}
    gets = {key for method, key in saved["calls"] if method == "GET"}
    assert puts == gets == set(expected)
    assert [args[0] for args in saved["argv"]] == ["put-dir"]
    assert saved["argv"][0][-2:] == ["--empty", "skip"]
    for key, payload in expected.items():
        if payload is None:
            directory = key.rsplit("/", 1)[0] + "/"
            manifest = json.loads(objects[key])
            assert {row["path"]: (row["bytes"], row["sha256"]) for row in manifest["files"]} == {
                path[len(directory):]: (len(value), hashlib.sha256(value).hexdigest())
                for path, value in expected.items() if path.startswith(directory) and value is not None
            }
