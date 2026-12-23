#!/usr/bin/env python3
"""Publish declared_only for the enforcing advisor from trusted base-branch rules."""
import base64
import importlib
import json
import os
import subprocess
import sys
from pathlib import Path


def gh_json(endpoint):
    result = subprocess.run(
        ["gh", "api", endpoint], check=True, capture_output=True, text=True, timeout=90,
    )
    return json.loads(result.stdout)


def classify(hub_dir):
    sys.path.insert(0, str(Path(hub_dir) / "scripts"))
    classify_human_required = importlib.import_module("review.risk_classification").classify_human_required

    repository = os.environ["REPOSITORY"]
    pr_number = os.environ["PR_NUMBER"]
    base_sha = os.environ["BASE_SHA"]
    head_sha = os.environ["HEAD_SHA"]

    def pr_facts():
        facts = gh_json(f"repos/{repository}/pulls/{pr_number}")
        if facts["base"]["sha"] != base_sha or facts["head"]["sha"] != head_sha:
            raise ValueError("pull_request_sha_changed")
        return facts

    initial_facts = pr_facts()
    files_result = subprocess.run(
        ["gh", "api", "--paginate", "--jq", ".[] | @base64",
         f"repos/{repository}/pulls/{pr_number}/files?per_page=100"],
        check=True, capture_output=True, text=True, timeout=120,
    )
    changes = []
    for line in files_result.stdout.splitlines():
        entry = json.loads(base64.b64decode(line, validate=True))
        path = entry["filename"]
        previous_path = entry.get("previous_filename")
        if not isinstance(path, str) or not path or (
            previous_path is not None and not isinstance(previous_path, str)
        ):
            raise ValueError("pull_request_file_path_invalid")
        changes.append((path, previous_path))
    final_facts = pr_facts()
    if final_facts["changed_files"] != initial_facts["changed_files"] or len(changes) != initial_facts["changed_files"]:
        raise ValueError("pull_request_file_listing_incomplete_or_changed")

    base_tree = gh_json(f"repos/{repository}/git/trees/{base_sha}")
    if base_tree["truncated"]:
        raise ValueError("base_tree_truncated")
    gate_tree = next((item for item in base_tree["tree"] if item["path"] == ".gate"), None)
    human_review_paths_text = None
    if gate_tree is not None:
        if gate_tree["type"] != "tree":
            raise ValueError("base_gate_path_is_not_tree")
        gate_contents = gh_json(f"repos/{repository}/git/trees/{gate_tree['sha']}")
        if gate_contents["truncated"]:
            raise ValueError("base_gate_tree_truncated")
        rules_blob = next((item for item in gate_contents["tree"] if item["path"] == "human-review-paths"), None)
        if rules_blob is not None:
            if rules_blob["type"] != "blob":
                raise ValueError("base_human_review_paths_is_not_blob")
            blob = gh_json(f"repos/{repository}/git/blobs/{rules_blob['sha']}")
            if blob["encoding"] != "base64":
                raise ValueError("base_human_review_paths_encoding_invalid")
            human_review_paths_text = base64.b64decode(
                "".join(blob["content"].split()), validate=True,
            ).decode("utf-8")
    if human_review_paths_text is None:
        return "false"
    classification = classify_human_required(tuple(changes), human_review_paths_text)
    rule_hits = classification["rule_hits"]
    if not isinstance(rule_hits, list) or any(not isinstance(hit, str) for hit in rule_hits):
        raise ValueError("human_path_classifier_result_invalid")
    human_hits = [hit for hit in rule_hits if hit.startswith("human:")]
    declared_hits = [hit for hit in human_hits if hit.startswith("human:declared:")]
    return "true" if declared_hits and len(declared_hits) == len(human_hits) else "false"


def main():
    declared_only = "error"
    detail = ""
    try:
        declared_only = classify(os.environ.get("GATE_HUB_DIR", "/opt/gate-hub"))
    except Exception as exc:
        detail = f" reason=classifier_failed type={type(exc).__name__}"
        print(f"::warning::ADVISOR-CLASSIFY{detail}", file=sys.stderr)
    line = f"ADVISOR-CLASSIFY declared_only={declared_only}{detail} head={os.environ['HEAD_SHA']}\n"
    print(line, end="")
    with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as summary:
        summary.write(line)
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as outputs:
        outputs.write(f"declared_only={declared_only}\n")


if __name__ == "__main__":
    main()
