from fnmatch import fnmatchcase
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
SENSITIVE_PATHS = (
    "scripts/v2_tag_promotion_evidence.py",
    "scripts/v2_tag_guard.py",
    "scripts/v2_source_failure_probe.sh",
    "tests/test_gate_caller_contract_guard.py",
)


@pytest.mark.parametrize("path", SENSITIVE_PATHS)
def test_v2_promotion_dependencies_require_human_review(path):
    patterns = (ROOT / ".gate/human-review-paths").read_text().splitlines()
    patterns = [line.strip() for line in patterns if line.strip() and not line.startswith("#")]
    assert path in patterns
    assert any(fnmatchcase(path, pattern) for pattern in patterns)
    assert not any(fnmatchcase("scripts/check_pinned_uses.py", pattern) for pattern in patterns)


@pytest.mark.parametrize("path", (
    "templates/caller-gate-v2.yml",
    "README.md",
    ".github/actionlint.yaml",
))
def test_onboarding_files_do_not_promise_feishu_notifications(path):
    text = (ROOT / path).read_text()
    assert "FEISHU_CI_WEBHOOK" not in text
    assert "FEISHU_CI_TITLE_PREFIX" not in text
