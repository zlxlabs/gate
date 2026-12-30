"""Lock the public tree against private hostnames, tailnet addresses, and repo names.

Patterns are assembled at runtime. This file is tracked, so the forbidden
literals must not appear contiguously in its source or the scan fails itself.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_SESSIONS = "docs/sessions"


def _join(*parts: str) -> str:
    return "".join(parts)


# Regex sources. Splits differ from the probes below so a shared typo cannot
# make both the scanner and its positive check vacuous in the same way.
_FORBIDDEN_SOURCES = (
    _join(r"\.", "ts", r"\.", "net"),
    _join("zlx-", "vm-"),
    _join("100", r"\.126\."),
    _join("VM", "201"),
    _join("boq-", "gen"),
    _join("fd-", "satisfaction-", "survey"),
    _join("Wechat", "Chat", "Room", "Summary"),
    _join("Ai", "Usage", "Monitor"),
)
_FORBIDDEN = re.compile("|".join(_FORBIDDEN_SOURCES).encode("ascii"))
_PROBES = (
    _join(".", "ts.", "net"),
    _join("zl", "x", "-vm-"),
    _join("100.", "126."),
    _join("V", "M201"),
    _join("boq", "-gen"),
    _join("fd-satisfaction", "-survey"),
    _join("WechatChatRoom", "Summary"),
    _join("AiUsage", "Monitor"),
)
_BENIGN = (
    "https://silo.example.test:9000",
    "100.100.100.100",
    "zlxlabs/example-repo",
    "self-hosted runner host",
    "VideoTranscriptAPI",
)


def _tracked_paths() -> list[str]:
    raw = subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT)
    return [item.decode("utf-8") for item in raw.split(b"\0") if item]


def _path_markers(rel: str) -> list[str]:
    found: list[str] = []
    for match in _FORBIDDEN.finditer(rel.encode("utf-8")):
        snippet = match.group().decode("ascii", "replace")
        found.append(f"{rel}:path:{snippet}")
    return found


def _forbidden_hits() -> list[str]:
    found: list[str] = []
    for rel in _tracked_paths():
        found.extend(_path_markers(rel))
        path = ROOT / rel
        if not path.is_file():
            continue
        data = path.read_bytes()
        for match in _FORBIDDEN.finditer(data):
            line = data[: match.start()].count(b"\n") + 1
            snippet = match.group().decode("ascii", "replace")
            found.append(f"{rel}:{line}:{snippet}")
    return found


def test_forbidden_pattern_matches_private_markers_and_ignores_public_lookalikes():
    for probe in _PROBES:
        assert _FORBIDDEN.search(probe.encode("ascii")), probe
    path_hit = _path_markers("cache/" + _PROBES[3] + "/volume")
    assert path_hit == ["cache/" + _PROBES[3] + "/volume:path:" + _PROBES[3]]
    for sample in _BENIGN:
        assert _FORBIDDEN.search(sample.encode("ascii")) is None, sample
        assert _path_markers("docs/" + sample) == []


def test_docs_sessions_is_not_in_the_public_tree():
    assert not (ROOT / _SESSIONS).exists()
    tracked = [
        rel
        for rel in _tracked_paths()
        if rel == _SESSIONS or rel.startswith(_SESSIONS + "/")
    ]
    assert tracked == []


def test_tracked_files_have_no_private_surface_markers():
    assert _forbidden_hits() == []
