"""The retired shadow workflow and caller template must remain absent."""
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]


def test_retired_shadow_workflow_and_template_are_absent():
    assert not (REPO_ROOT / ".github/workflows/gate-shadow-v2.yml").exists()
    assert not (REPO_ROOT / "templates/caller-gate-shadow-v2.yml").exists()
