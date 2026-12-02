"""Focused gate io implementation for gate aggregate."""
from __future__ import annotations

import importlib.util
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Optional

GATE_ROOT = Path(__file__).resolve().parents[3]

from gate_aggregate_models import (
    ACTIONS_BOT_ID, ACTIONS_BOT_LOGIN, DISPOSITION_ARTIFACT_PREFIX, DispositionScan,
    GITHUB_API_TIMEOUT_SECONDS, MAX_REPO_WIDE_HISTORY_PAGES,
    SILO_CLI_CALL_TIMEOUT_SECONDS, SILO_DISPOSITION_TIER,
    _ACTIVE_PUBLISH_BUDGET, _PublishBudgetExhausted, _is_strict_int,
)

_MODELS_NAME = "gate_aggregate_models"
_MODELS = sys.modules.get(_MODELS_NAME)
if _MODELS is None:
    _MODELS_SPEC = importlib.util.spec_from_file_location(
        _MODELS_NAME, Path(__file__).with_name("aggregate_models.py")
    )
    assert _MODELS_SPEC and _MODELS_SPEC.loader
    _MODELS = importlib.util.module_from_spec(_MODELS_SPEC)
    sys.modules[_MODELS_NAME] = _MODELS
    _MODELS_SPEC.loader.exec_module(_MODELS)

_CONVERGENCE_NAME = "gate_convergence_from_aggregate"
_CONVERGENCE = sys.modules.get(_CONVERGENCE_NAME)
if _CONVERGENCE is None:
    _CONVERGENCE_SPEC = importlib.util.spec_from_file_location(
        _CONVERGENCE_NAME, Path(__file__).with_name("convergence.py")
    )
    assert _CONVERGENCE_SPEC and _CONVERGENCE_SPEC.loader
    _CONVERGENCE = importlib.util.module_from_spec(_CONVERGENCE_SPEC)
    sys.modules[_CONVERGENCE_NAME] = _CONVERGENCE
    _CONVERGENCE_SPEC.loader.exec_module(_CONVERGENCE)


def _download_terminal_zip(*, token: str, url: str, _ports: Any = None) -> bytes:
    """Download one terminal zip while keeping GitHub auth off signed blobs."""
    opener = urllib.request.build_opener(_ports._NoRedirectHandler())
    budget = _ACTIVE_PUBLISH_BUDGET.get()
    api_headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "gate-aggregator",
    }

    def open_once(request: urllib.request.Request) -> bytes:
        timeout = budget.timeout() if budget is not None else GITHUB_API_TIMEOUT_SECONDS
        try:
            with opener.open(request, timeout=timeout) as response:
                raw = response.read()
        except (socket.timeout, TimeoutError) as exc:
            if budget is not None:
                try:
                    budget.timeout()
                except _PublishBudgetExhausted as budget_exc:
                    raise budget_exc from exc
            raise
        if budget is not None:
            budget.timeout()
        return raw

    request = urllib.request.Request(url, headers=api_headers, method="GET")
    try:
        return open_once(request)
    except urllib.error.HTTPError as exc:
        if exc.code != 302:
            raise
        location = exc.headers.get("Location") if exc.headers is not None else None
        if not isinstance(location, str) or not location:
            raise ValueError("artifact zip redirect did not include a Location header")
        if urllib.parse.urlsplit(location).hostname is None:
            raise ValueError("artifact zip redirect Location is not an absolute URL")
        redirect_headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "gate-aggregator",
        }
        if urllib.parse.urlsplit(location).hostname.lower() == "api.github.com":
            redirect_headers.update(api_headers)
        return open_once(urllib.request.Request(location, headers=redirect_headers, method="GET"))

def _github_json(*, token: str, url: str, _ports: Any = None) -> Any:
    raw = _ports._github_request(token=token, url=url)
    return json.loads(raw) if raw else None

def _github_identity(token: str, _ports: Any = None) -> dict[str, Any]:
    try:
        payload = _ports._github_json(token=token, url="https://api.github.com/user")
    except urllib.error.HTTPError as exc:
        if exc.code not in (403, 404):
            raise
        return {"id": ACTIONS_BOT_ID, "login": ACTIONS_BOT_LOGIN, "identity_source": "actions_bot_fallback"}
    if not isinstance(payload, dict) or not _is_strict_int(payload.get("id")) or not isinstance(payload.get("login"), str) or not payload["login"]:
        raise ValueError("GitHub identity response is missing a strict numeric id or login")
    return {"id": payload["id"], "login": payload["login"], "identity_source": "user_api"}

def _fetch_panel_comments(*, token: str, repository: str, pr_number: int, _ports: Any = None) -> list[dict[str, Any]]:
    comments: list[dict[str, Any]] = []
    page = 1
    while True:
        payload = _ports._github_json(
            token=token,
            url=f"https://api.github.com/repos/{repository}/issues/{pr_number}/comments?per_page=100&page={page}",
        )
        if not isinstance(payload, list) or any(not isinstance(comment, dict) for comment in payload):
            raise ValueError("PR comments response has an invalid shape")
        comments.extend(payload)
        if len(payload) < 100:
            return comments
        page += 1

def _post_issue_comment(*, repository: str, pr_number: int, body: str, token: str, _ports: Any = None) -> None:
    _ports._github_request(
        token=token,
        url=f"https://api.github.com/repos/{repository}/issues/{pr_number}/comments",
        method="POST",
        payload={"body": body},
    )

def _patch_issue_comment(*, repository: str, comment_id: int, body: str, token: str, _ports: Any = None) -> None:
    _ports._github_request(
        token=token,
        url=f"https://api.github.com/repos/{repository}/issues/comments/{comment_id}",
        method="PATCH",
        payload={"body": body},
    )

def _delete_issue_comment(*, repository: str, comment_id: int, token: str, _ports: Any = None) -> None:
    _ports._github_request(
        token=token,
        url=f"https://api.github.com/repos/{repository}/issues/comments/{comment_id}",
        method="DELETE",
    )

def _read_audit_file(audit_dir: Optional[Path], _ports: Any = None) -> tuple[Any, Optional[str], Optional[bytes]]:
    """Read the sole downloaded audit and retain the exact producer bytes."""
    if audit_dir is None or not audit_dir.is_dir():
        return None, "audit directory not present (download step likely found no artifact)", None
    candidates = sorted(p for p in audit_dir.iterdir() if p.suffix == ".json")
    if not candidates:
        return None, f"no *.json file found under {audit_dir}", None
    if len(candidates) > 1:
        names = ", ".join(p.name for p in candidates)
        return None, f"expected exactly one audit file under {audit_dir}, found {len(candidates)}: {names}", None
    try:
        raw = candidates[0].read_bytes()
        return json.loads(raw.decode("utf-8")), None, raw
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, f"could not parse {candidates[0].name}: {exc}", None

def _write_convergence_receipt(path: str, receipt: Any, _ports: Any = None) -> None:
    """Write one canonical receipt payload before any terminal publication."""
    _CONVERGENCE.validate_receipt(receipt, receipt.scope)
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(
        receipt.as_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    temporary_path = target.with_name(f".{target.name}.tmp")
    temporary_path.write_bytes(payload)
    temporary_path.replace(target)

def _read_disposition_zip(raw: bytes, _ports: Any = None) -> dict[str, Any]:
    with zipfile.ZipFile(io.BytesIO(raw)) as bundle:
        names = [name for name in bundle.namelist() if not name.endswith("/")]
        if len(names) != 1:
            raise ValueError(
                f"disposition artifact must contain exactly one file, found {len(names)}"
            )
        payload = json.loads(bundle.read(names[0]))
    if not isinstance(payload, dict):
        raise ValueError("disposition receipt payload must be a JSON object")
    return payload

def _disposition_scan_issue(source: str, reason: str, error: Exception | None = None) -> str:
    issue = f"{source}:{reason}"
    category = type(error).__name__ if error is not None else "none"
    print(f"::warning::Disposition receipt scan incomplete reason={issue} error={category}")
    return issue

def _fetch_github_disposition_receipts(
    *, token: str, repository: str, repository_id: int, pr_number: int,
    _ports: Any = None) -> DispositionScan:
    """Scan at most five pages without treating a partial listing as exhaustive."""
    artifacts: list[dict[str, Any]] = []
    issues: list[str] = []
    seen = 0
    for page in range(1, MAX_REPO_WIDE_HISTORY_PAGES + 1):
        try:
            payload = _ports._github_json(
                token=token,
                url=f"https://api.github.com/repos/{repository}/actions/artifacts?per_page=100&page={page}",
            )
        except Exception as exc:
            issues.append(_disposition_scan_issue("github", "list_failed", exc))
            break
        rows = payload.get("artifacts") if isinstance(payload, dict) else None
        total = payload.get("total_count") if isinstance(payload, dict) else None
        if (
            not isinstance(rows, list) or len(rows) > 100
            or any(not isinstance(row, dict) or not isinstance(row.get("name"), str) for row in rows)
            or (total is not None and (not _is_strict_int(total) or total < 0))
        ):
            issues.append(_disposition_scan_issue("github", "invalid_list"))
            break
        seen += len(rows)
        artifacts.extend(
            row for row in rows if row["name"].startswith(DISPOSITION_ARTIFACT_PREFIX)
            and row.get("expired") is not True
        )
        if len(rows) < 100 or page == MAX_REPO_WIDE_HISTORY_PAGES:
            reached_tail = total == seen if total is not None else len(rows) < 100
            if not reached_tail:
                issues.append(_disposition_scan_issue("github", "pagination_unconfirmed"))
            break

    receipts: list[Any] = []
    read_issue = None
    for artifact in artifacts:
        archive_url = artifact.get("archive_download_url")
        try:
            if not isinstance(archive_url, str) or not archive_url.strip():
                raise ValueError("missing archive URL")
            raw = _ports._download_terminal_zip(token=token, url=archive_url)
        except Exception as exc:
            if read_issue is None:
                read_issue = _disposition_scan_issue("github", "artifact_read_failed", exc)
            continue
        try:
            receipt = _CONVERGENCE.parse_disposition_receipt(_ports._read_disposition_zip(raw))
        except (ValueError, _CONVERGENCE.ReceiptValidationError):
            # Successfully read but not compliant: not a missing receipt.
            continue
        except Exception as exc:
            if read_issue is None:
                read_issue = _disposition_scan_issue("github", "artifact_read_failed", exc)
            continue
        if receipt.pr_number == pr_number and receipt.repository_id == str(repository_id):
            receipts.append(receipt)
    if read_issue is not None:
        issues.append(read_issue)
    return DispositionScan(tuple(receipts), tuple(issues))

def _silo_configured(_ports: Any = None) -> bool:
    return bool((os.environ.get("SILO_ENDPOINT") or "").strip())

def _silo_cli(argv: list[str], timeout_s: float = SILO_CLI_CALL_TIMEOUT_SECONDS, _ports: Any = None) -> subprocess.CompletedProcess:
    # Silo 客户端是纯标准库（scripts/silo_store.py 自签 SigV4）：直接用当前
    # 解释器执行，禁止经由 uv/pip 在运行期取包。SILO_STORE 允许覆盖是为了
    # 让测试打桩与 job 稀疏检出能指向同一份仓内脚本，不接受仓外路径以外的
    # 任何包管理器入口。仓内调用点必须显式传 timeout_s（deadline 剩余或
    # SILO_CLI_CALL_TIMEOUT_SECONDS）；默认值只服务于仓外无超时语义的探针
    # （tests/test_no_runtime_install.py），且本身就是有界的。
    store_path = os.environ.get("SILO_STORE") or str(GATE_ROOT / "scripts" / "silo_store.py")
    return subprocess.run(
        [sys.executable, store_path, *argv],
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout_s,
    )

def _silo_objects_under(prefix: str, timeout_s: float, _ports: Any = None) -> list[tuple[str, bytes]]:
    """Return (key, body) pairs under a Silo prefix. Raises on listing/get failure."""
    import tempfile

    with tempfile.TemporaryDirectory(prefix="silo-scan-") as dest:
        proc = _ports._silo_cli(["list", "--prefix", prefix, "--dest", dest], timeout_s)
        if proc.returncode != 0:
            raise RuntimeError((proc.stderr or proc.stdout or "silo list failed").strip())
        keys = [line for line in proc.stdout.splitlines() if line.strip()]
        objects = []
        for key in keys:
            parts = key.split("/", 3)
            if len(parts) != 4:
                raise ValueError(f"silo key is not tier/repo_id/artifact_name/path: {key}")
            path = Path(dest) / parts[2] / parts[3]
            objects.append((key, path.read_bytes()))
        return objects

def _fetch_silo_disposition_receipts(*, repository_id: int, pr_number: int, _ports: Any = None) -> DispositionScan:
    prefix = f"{SILO_DISPOSITION_TIER}/{repository_id}/{DISPOSITION_ARTIFACT_PREFIX}"
    try:
        objects = _ports._silo_objects_under(prefix, SILO_CLI_CALL_TIMEOUT_SECONDS)
    except Exception as exc:
        return DispositionScan(issues=(_disposition_scan_issue("silo", "list_or_download_failed", exc),))
    receipts: list[Any] = []
    for _, raw in objects:
        try:
            receipt = _CONVERGENCE.parse_disposition_receipt(json.loads(raw))
        except (ValueError, _CONVERGENCE.ReceiptValidationError):
            continue
        if receipt.pr_number == pr_number and receipt.repository_id == str(repository_id):
            receipts.append(receipt)
    return DispositionScan(tuple(receipts))

def _receipt_merge_key(receipt: Any, _ports: Any = None) -> str:
    return _CONVERGENCE.disposition_receipt_artifact_name(receipt)

def _merge_disposition_receipts(github: tuple[Any, ...], silo: tuple[Any, ...], _ports: Any = None) -> tuple[Any, ...]:
    by_name: dict[str, Any] = {}
    for receipt in github:
        by_name[_ports._receipt_merge_key(receipt)] = receipt
    for receipt in silo:
        by_name[_ports._receipt_merge_key(receipt)] = receipt
    return tuple(by_name.values())

def _fetch_disposition_receipts(
    *, token: str, repository: str, repository_id: int, pr_number: int,
    _ports: Any = None) -> DispositionScan:
    """Preserve each enabled source's gaps alongside the deduplicated receipts."""
    github = _ports._fetch_github_disposition_receipts(
        token=token, repository=repository, repository_id=repository_id, pr_number=pr_number,
    )
    silo = DispositionScan()
    if _ports._silo_configured():
        silo = _ports._fetch_silo_disposition_receipts(repository_id=repository_id, pr_number=pr_number)
    return DispositionScan(
        _ports._merge_disposition_receipts(github.receipts, silo.receipts), github.issues + silo.issues,
    )
