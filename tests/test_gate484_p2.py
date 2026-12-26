"""Cross-boundary regressions for gate #484; all test traffic is local or stubbed."""

import hashlib
import importlib.util
import io
import json
import os
import socket
import subprocess
import sys
import urllib.error
import urllib.request
import urllib.response
from email.message import Message
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import parse_qs, urlsplit
from xml.sax.saxutils import escape

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
ACTIONS = ROOT / ".github/actions"


@pytest.fixture(autouse=True)
def _isolate_git_config(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


def _run(*args, cwd, env=None, check=True):
    return subprocess.run(args, cwd=cwd, env=os.environ | (env or {}), check=check,
                          capture_output=True, text=True, timeout=30)


@pytest.fixture(scope="module")
def workflow():
    jobs = yaml.safe_load((ROOT / ".github/workflows/gate-v2.yml").read_text())["jobs"]
    return {step["name"]: step["run"] for job in jobs.values()
            for step in job.get("steps", []) if "name" in step and "run" in step}


def test_archive_resumes_only_matching_unfinished_upload(tmp_path, workflow):
    source = tmp_path / "diagnostics"
    source.mkdir()
    raw = source / "attempt-1-codex-sub-raw-output.txt"
    raw.write_bytes(b"fixture diagnostic\n")
    _run("bash", "-euo", "pipefail", "-c", workflow["Write primary review diagnostics manifest"],
         cwd=tmp_path, env={"DIAGNOSTICS_DIR": str(source), "RUN_ATTEMPT": "1"})
    diagnostics_manifest = source / "manifest.json"
    artifact = "primary-review-diagnostics-v2-123-" + "a" * 40 + "-999-1"
    prefix = f"archive/123/{artifact}/"
    raw_key, diagnostics_key, seal_key = (prefix + name for name in
                                         (raw.name, diagnostics_manifest.name, "archive-manifest-v1.json"))
    objects, puts, gets, listed = {}, [], [], []
    failed_keys = {diagnostics_key}

    class Silo(BaseHTTPRequestHandler):
        def reply(self, status, data=b""):
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_PUT(self):
            key = self.path.removeprefix("/ci-artifacts/")
            payload = self.rfile.read(int(self.headers["Content-Length"]))
            puts.append((key, payload))
            if key in failed_keys:
                return self.reply(500, b"<Error><Code>InternalError</Code></Error>")
            objects[key] = payload
            self.reply(200)

        def do_GET(self):
            url = urlsplit(self.path)
            if url.path == "/ci-artifacts/":
                requested = parse_qs(url.query)["prefix"][0]
                listed.append(requested)
                items = "".join(f"<Contents><Key>{escape(key)}</Key></Contents>"
                                for key in sorted(objects) if key.startswith(requested))
                return self.reply(200, f"<ListBucketResult><IsTruncated>false</IsTruncated>{items}</ListBucketResult>".encode())
            key = url.path.removeprefix("/ci-artifacts/")
            gets.append(key)
            self.reply(200, objects[key])

        def log_message(self, *_):
            pass

    with HTTPServer(("127.0.0.1", 0), Silo) as server:
        env = {"SILO_BUCKET": "ci-artifacts", "SILO_ENDPOINT": f"http://127.0.0.1:{server.server_port}",
               "AWS_ACCESS_KEY_ID": "fixture", "AWS_SECRET_ACCESS_KEY": "fixture"}

        def store(*args):
            return _run(sys.executable, ROOT / "scripts/silo_store.py", *args, cwd=tmp_path, env=env, check=False)

        def upload():
            return store("put-dir", "--tier", "archive", "--repo-id", "123", "--name", artifact, "--dir", source)

        def assert_refused():
            before, before_puts = objects.copy(), puts.copy()
            result = upload()
            assert result.returncode != 0 and "refusing to overwrite" in result.stderr
            assert objects == before and puts == before_puts

        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            first = upload()
            assert first.returncode != 0
            event, = [json.loads(line.removeprefix("SILO-REQUEST-FAILED ")) for line in first.stderr.splitlines()
                      if line.startswith("SILO-REQUEST-FAILED ")]
            assert event["s3_error_code"] == "InternalError"
            expected = {raw_key: raw.read_bytes(), diagnostics_key: diagnostics_manifest.read_bytes()}
            assert puts == list(expected.items()) and gets == [raw_key]
            assert objects == {raw_key: expected[raw_key]}
            failed_keys.clear()

            foreign = prefix + "foreign.json"
            objects[foreign] = b"unrelated"
            assert_refused()
            del objects[foreign]
            objects[raw_key] = b"X" * len(expected[raw_key])
            assert_refused()
            objects[raw_key] = expected[raw_key]

            puts.clear()
            gets.clear()
            resumed = upload()
            assert resumed.returncode == 0, resumed.stderr
            assert puts == [(diagnostics_key, expected[diagnostics_key]), (seal_key, objects[seal_key])]
            assert gets == [raw_key, diagnostics_key, seal_key]
            assert objects == expected | {seal_key: objects[seal_key]}
            downloaded = tmp_path / "downloaded"
            store("get", "--key", seal_key, "--dest", downloaded).check_returncode()
            assert json.loads(downloaded.read_bytes()) == {
                "schema_version": 1, "repository_id": "123", "artifact_name": artifact,
                "files": [{"path": key.removeprefix(prefix), "bytes": len(data),
                           "sha256": hashlib.sha256(data).hexdigest()} for key, data in expected.items()],
            }
            assert_refused()

            advisory_name = "advisory-event-claude-1234-1"
            advisory_seal = f"archive/123/{advisory_name}/archive-manifest-v1.json"
            sealed_bytes = b'{"schema_version":1,"files":[]}\n'
            objects[advisory_seal] = sealed_bytes
            puts.clear()
            gets.clear()
            listed.clear()
            for name, source_files in (
                (advisory_name, {r"\archive-manifest-v1.json": sealed_bytes, "event.json": b"{}\n"}),
                ("advisory-event-claude-1234-2", {r"\event.json": b"different bytes", "event.json": b"{}\n"}),
            ):
                advisory = tmp_path / name
                advisory.mkdir()
                for filename, payload in source_files.items():
                    (advisory / filename).write_bytes(payload)
                rejected = store("put-dir", "--tier", "archive", "--repo-id", "123", "--name", name, "--dir", advisory)
                assert rejected.returncode != 0 and "collides with generated" in rejected.stderr
                assert not puts and not gets and not listed
                assert objects[advisory_seal] == sealed_bytes
        finally:
            server.shutdown()
            thread.join()


@pytest.fixture
def caller(tmp_path):
    repo = tmp_path / "caller"
    repo.mkdir()
    _run("git", "init", "-q", cwd=repo)
    _run("git", "config", "user.name", "Fixture", cwd=repo)
    _run("git", "config", "user.email", "fixture@example.invalid", cwd=repo)
    code = repo / "app.py"
    code.write_text("base = True\n")
    _run("git", "add", "app.py", cwd=repo)
    _run("git", "commit", "-qm", "base", cwd=repo)
    base = _run("git", "rev-parse", "HEAD", cwd=repo).stdout.strip()
    code.write_text("".join(f"line_{i} = {i}\n" for i in range(12)))
    _run("git", "commit", "-qam", "head", cwd=repo)
    return repo, base, _run("git", "rev-parse", "HEAD", cwd=repo).stdout.strip()


class Reply:
    def __init__(self, payload, *, link="", timeout=False):
        self.payload = payload
        self.headers = {"Link": link}
        self.timeout = timeout

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def read(self):
        if self.timeout:
            raise socket.timeout("fixture response body timed out")
        return json.dumps(self.payload).encode()


@pytest.fixture
def preflight_module():
    spec = importlib.util.spec_from_file_location("gate484_preflight", ACTIONS / "pr-size-preflight/preflight.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def preflight(tmp_path, caller, monkeypatch, preflight_module):
    repo, base, head = caller
    monkeypatch.chdir(repo)
    monkeypatch.delenv("GATE_HUB_GIT_MIRROR_DIR", raising=False)
    monkeypatch.setenv("GITHUB_REPOSITORY", "zlxlabs/gate")
    monkeypatch.setenv("GH_TOKEN", "fixture")

    def measure(name, mode="ok", *, threshold=2, pr=0, api=None):
        directory = tmp_path / name
        directory.mkdir()
        output, outputs, summary = (directory / part for part in ("pr-size-preflight.json", "outputs", "summary"))

        def transport(request, timeout):
            if "/compare/" not in request.full_url and api is not None:
                return api(request)
            assert request.get_method() == "GET" and request.full_url.endswith(f"/compare/{base}...{head}")
            assert timeout == 20
            if mode == "503":
                raise urllib.error.HTTPError(request.full_url, 503, "fixture", {}, None)
            if mode == "headers-timeout":
                raise TimeoutError("fixture response headers timed out")
            return Reply({"merge_base_commit": {"sha": base}}, timeout=(mode == "body-timeout"))

        monkeypatch.setattr(urllib.request, "urlopen", transport)
        monkeypatch.setattr(urllib.request.OpenerDirector, "open", lambda self, request, timeout: transport(request, timeout))
        monkeypatch.setenv("PR_NUMBER", str(pr))
        monkeypatch.setenv("GITHUB_OUTPUT", str(outputs))
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
        monkeypatch.setattr(sys, "argv", ["preflight.py", "--base-sha", base, "--head-sha", head,
            "--max-diff-lines", str(threshold), "--warn-lines", str(threshold + 1),
            "--max-review-shards", "2", "--output", str(output)])
        return preflight_module.main(), output, outputs, summary

    return measure


def test_body_read_timeout_publishes_same_outputs_as_http_503(preflight, caller):
    _assert_timeout_outputs_match_http_503(preflight, caller, "body-timeout")


def test_header_timeout_publishes_same_outputs_as_http_503(preflight, caller):
    _assert_timeout_outputs_match_http_503(preflight, caller, "headers-timeout")


def _assert_timeout_outputs_match_http_503(preflight, caller, mode):
    rc, file, outputs, summary = preflight("timeout", mode)
    control_rc, control_file, control_outputs, control_summary = preflight("http503", "503")
    result, control = json.loads(file.read_bytes()), json.loads(control_file.read_bytes())
    assert rc == control_rc == 1
    assert outputs.read_bytes() == control_outputs.read_bytes() == b"reviewable-lines=\npreflight-result=unavailable\nmerge-base-sha=\nexcluded-files=[]\n"
    assert summary.read_bytes() == control_summary.read_bytes() and b"Status: `unavailable`" in summary.read_bytes()
    assert result["base_sha"] == caller[1] and result["head_sha"] == caller[2]
    assert result["reviewable"] is False and result["reviewable_lines"] is None
    assert result["preflight_result"] == result["classification"] == result["measurement_status"] == "unavailable"
    assert "timed out" in result.pop("measurement_error") and "HTTP 503" in control.pop("measurement_error")
    assert result.pop("measured_at") and control.pop("measured_at")
    assert result == control


def test_ledger_does_not_turn_unavailable_into_size_block(caller, preflight, workflow):
    repo, base, head = caller
    for mode, verdict, review_status in [("ok", "blocked", "blocked_by_size"), ("503", "unavailable", "unavailable")]:
        rc, file, outputs, _ = preflight(mode, mode)
        assert rc == 1 and f"preflight-result={verdict}\n" in outputs.read_text()
        bundle, dest = file.parent / "bundle", file.parent / "rehydrated"
        _run("bash", "-c", workflow["Publish v2 review ledger inputs"], cwd=repo, env={
            "PREFLIGHT": str(file), "INSTALL": str(file.parent / "missing-install"),
            "PREFLIGHT_OUTCOME": "failure", "ENTRY_INSTALL_RESULT_OUTCOME": "skipped", "INSTALL_OUTCOME": "skipped",
            "GITHUB_OUTPUT": str(bundle),
        })
        header, payload, footer = bundle.read_bytes().splitlines()
        assert header == b"bundle<<" + footer and json.loads(payload)["preflight"].encode() == file.read_bytes()
        _run("bash", "-c", workflow["Download v2 review ledger inputs"], cwd=repo,
             env={"LEDGER_INPUT_BUNDLE": payload.decode(), "DEST": str(dest)})
        rehydrated, ledger, summary = dest / file.name, dest / "ledger.jsonl", dest / "ledger-summary"
        assert rehydrated.read_bytes() == file.read_bytes()
        result = _run(sys.executable, ACTIONS / "review-ledger/build_ledger.py",
            "--audit-path", dest / "missing-audit", "--install-path", dest / "install-result.json",
            "--preflight-path", rehydrated, "--output", ledger, "--repository", "zlxlabs/gate", "--pr-number", "7",
            "--run-id", "999", "--run-attempt", "1", "--head-sha", head, "--expected-repository-id", "123",
            "--expected-base-sha", base, "--expected-caller-sha", head, "--expected-reusable-workflow-sha", head,
            "--codex-expected", "false", cwd=repo, env={"GITHUB_STEP_SUMMARY": str(summary)})
        row, = ledger.read_bytes().splitlines()
        entry = json.loads(row)
        assert json.loads(result.stdout) == entry and entry["preflight"]["preflight_result"] == verdict
        assert entry["review"]["status"] == review_status
        assert f"Review status: `{review_status}`" in summary.read_text()


def test_sticky_comment_patches_second_page_marker_and_clears_it(preflight, caller):
    api_root = "https://api.github.com"
    list_url = f"{api_root}/repos/zlxlabs/gate/issues/482/comments?per_page=100"
    # Link captured from the real issue comments endpoint (per_page=1), scaled to 100.
    second = f"{api_root}/repositories/1295374164/issues/482/comments?per_page=100&page=2"
    link = f'<{second}>; rel="next", <{second}>; rel="last"'
    marker = "<!-- pr-size-preflight -->"
    sticky = {"id": 901, "body": marker + " old"}
    patch_url = f"{api_root}/repos/zlxlabs/gate/issues/comments/901"
    pull_url = f"{api_root}/repos/zlxlabs/gate/pulls/482"
    calls = []

    def api(request):
        method, url = request.get_method(), request.full_url
        calls.append((method, url))
        if url == pull_url:
            return Reply({"head": {"sha": caller[2]}})
        if url == list_url:
            return Reply([{"id": n, "body": "ordinary"} for n in range(1, 101)], link=link)
        if url == second:
            return Reply([sticky], link=f'<{list_url}>; rel="prev"')
        if method == "PATCH" and url == patch_url:
            sticky["body"] = json.loads(request.data)["body"]
        return Reply(sticky)

    for threshold, rc, text in [(2, 1, "超过完整审查能力"), (20, 0, "此前的大 PR 提醒已解除")]:
        calls.clear()
        assert preflight(str(threshold), threshold=threshold, pr=482, api=api)[0] == rc
        assert calls == [("GET", pull_url), ("GET", list_url), ("GET", second), ("PATCH", patch_url)]
        assert marker in sticky["body"] and text in sticky["body"] and caller[2] in sticky["body"]


@pytest.mark.parametrize("pages", [1, 2])
def test_sticky_comment_stops_at_repeated_page(preflight, caller, capsys, pages):
    pull = "https://api.github.com/repos/zlxlabs/gate/pulls/482"
    first = "https://api.github.com/repos/zlxlabs/gate/issues/482/comments?per_page=100"
    second = "https://api.github.com/repositories/1295374164/issues/482/comments?per_page=100&page=2"
    requested = []

    def api(request):
        requested.append((request.get_method(), request.full_url))
        assert requested.count(requested[-1]) == 1, "test transport aborts a repeated request"
        if request.full_url == pull:
            return Reply({"head": {"sha": caller[2]}})
        next_page = second if pages == 2 and request.full_url == first else first
        return Reply([{"id": 901, "body": "<!-- pr-size-preflight --> old"}], link=f'<{next_page}>; rel="next"')

    rc, _, outputs, _ = preflight("cycle", pr=482, api=api)
    assert rc == 1 and b"preflight-result=blocked\n" in outputs.read_bytes()
    expected = [("GET", pull), ("GET", first)]
    if pages == 2:
        expected.append(("GET", second))
    assert requested == expected  # In particular, no PATCH or POST after the bad Link.
    assert "could not update PR size comment (ValueError): GitHub pagination link repeats a visited page" in capsys.readouterr().out


def test_pagination_blocks_cross_origin_redirect_before_sending_auth(preflight_module, monkeypatch):
    first = "https://api.github.com/repos/zlxlabs/gate/issues/482/comments"
    same_origin = "https://api.github.com/repositories/1295374164/issues/482/comments"
    other_origin = "https://other.invalid/comments"
    redirects = {first: same_origin, same_origin: other_origin}
    requested = []

    def https_open(_handler, request):
        url = request.full_url
        requested.append((url, request.get_header("Authorization")))
        headers = Message()
        if url in redirects:
            headers["Location"] = redirects[url]
        redirect = url in redirects
        reply = urllib.response.addinfourl(io.BytesIO(b"" if redirect else b"[]"), headers, url, 302 if redirect else 200)
        reply.msg = "Found" if redirect else "OK"
        return reply

    # Replace the last transport hop only; real urllib runs its redirect chain.
    monkeypatch.setenv("no_proxy", "*")
    monkeypatch.setattr(urllib.request, "_opener", None)
    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", https_open)
    with pytest.raises(ValueError, match="pagination redirect points outside the API origin"):
        preflight_module._request("fixture", "GET", first, paginate=True)
    assert requested == [(first, "Bearer fixture"), (same_origin, "Bearer fixture")]


@pytest.mark.parametrize("missing_slot", ["base", "head"])
def test_source_reports_cold_borrow_then_present(tmp_path, caller, missing_slot):
    repo, base, head = caller
    mirror, shallow, argv_log = (tmp_path / part for part in ("mirror", "shallow", "client-argv"))
    bare = mirror / "zlxlabs/gate.git"
    bare.parent.mkdir(parents=True)
    (mirror / "SOURCE-MODE").write_bytes(b"service\n")
    _run("git", "clone", "-q", "--bare", repo, bare, cwd=tmp_path)
    (bare / "consume.lock").touch()
    _run("git", "--git-dir", bare, "update-ref", f"refs/demand/{base}", base, cwd=tmp_path)
    _run("git", "clone", "-q", "--depth=1", repo.as_uri(), shallow, cwd=tmp_path)
    client = mirror / "git-source-prepare"
    client.write_text('''#!/usr/bin/env python3
import json, os, sys
with open(os.environ["CLIENT_ARGV"], "a") as out:
    out.write(json.dumps(sys.argv[1:]) + "\\n")
args = dict(zip(sys.argv[1::2], sys.argv[2::2]))
print("GIT-SOURCE-PREPARE-V1 " + json.dumps({"source": "cold", "status": "ready", "code": None,
      "repository": args["--repository"], "commit_sha": args["--commit"], "elapsed_ms": 1}), file=sys.stderr)
''')
    client.chmod(0o755)
    env = {"PYTHONPATH": str(ROOT), "GATE_HUB_GIT_MIRROR_DIR": str(mirror), "CLIENT_ARGV": str(argv_log)}
    producer = '''from pathlib import Path
import sys
from scripts.gate_source import ensure_commits
ensure_commits(Path.cwd(), "zlxlabs/gate", *sys.argv[1:])'''
    assert _run("git", "cat-file", "-e", f"{base}^{{commit}}", cwd=shallow, check=False).returncode != 0
    endpoints = (base, head) if missing_slot == "base" else (head, base)
    cold = _run(sys.executable, "-c", producer, *endpoints, cwd=shallow, env=env)
    _run("git", "cat-file", "-e", f"{base}^{{commit}}", cwd=shallow)
    warm = _run(sys.executable, "-c", producer, *endpoints, cwd=shallow, env=env)
    assert (shallow / ".git/objects/info/alternates").read_bytes() == f"{bare / 'objects'}\n".encode()
    argv, = map(json.loads, argv_log.read_bytes().splitlines())
    assert argv[:5] == ["--repository", "zlxlabs/gate", "--commit", base, "--deadline-epoch"] and int(argv[5]) > 0
    for result, source in [(cold, "cold"), (warm, "present")]:
        marker, event = result.stdout.strip().split(" ", 1)
        assert marker == "GATE-SOURCE-V1"
        payload = json.loads(event)
        assert payload.pop("elapsed_ms") >= 0
        assert payload == {"mode": "service", "step": "ensure", "source": source, "reason": "ok",
                           "repository": "zlxlabs/gate", "commit_sha": endpoints[1]}
