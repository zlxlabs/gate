from __future__ import annotations

import ast
import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from _gate_aggregator_support import AGGREGATOR, ROOT, imported_modules, sibling_imports
NEW_MODULES = (
    "aggregate_models.py",
    "disposition_projection.py",
    "finding_relations.py",
    "decision.py",
)


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def test_pure_split_uses_one_model_and_contextvar_identity():
    aggregate = _load("aggregate_pure_split_contract_aggregate", AGGREGATOR / "aggregate.py")
    models = importlib.import_module("aggregate_models")
    decision = importlib.import_module("decision")
    finding_relations = importlib.import_module("finding_relations")

    assert aggregate.Identity is models.Identity is decision.Identity
    assert aggregate.Outcome is models.Outcome is decision.Outcome
    assert finding_relations.Outcome is models.Outcome
    assert aggregate._ACTIVE_PUBLISH_BUDGET is models._ACTIVE_PUBLISH_BUDGET
    assert aggregate._ACTIVE_PUBLISH_BUDGET.get() is None


def test_pure_modules_have_downward_dag_and_no_network_or_process_io_imports():
    forbidden = {"http", "socket", "subprocess", "urllib", "requests"}
    for filename in NEW_MODULES:
        imported = imported_modules(AGGREGATOR / filename)
        assert not imported & forbidden, f"{filename} imported I/O modules: {imported & forbidden}"

    edges = {
        filename: sibling_imports(AGGREGATOR / filename) & set(NEW_MODULES)
        for filename in NEW_MODULES
    }

    assert edges == {
        "aggregate_models.py": set(),
        "disposition_projection.py": set(),
        "finding_relations.py": {"aggregate_models.py"},
        "decision.py": {"aggregate_models.py", "disposition_projection.py"},
    }
    visited: set[str] = set()
    visiting: set[str] = set()

    def visit(filename: str) -> None:
        assert filename not in visiting, f"pure-module import cycle includes {filename}"
        if filename in visited:
            return
        visiting.add(filename)
        for dependency in edges[filename]:
            visit(dependency)
        visiting.remove(filename)
        visited.add(filename)

    for filename in NEW_MODULES:
        visit(filename)


def test_aggregate_imports_all_pure_split_modules():
    assert set(NEW_MODULES) <= sibling_imports(AGGREGATOR / "aggregate.py")


def test_only_cross_directory_gate_source_uses_spec_loading():
    spec_calls = []
    for path in sorted(AGGREGATOR.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr == "spec_from_file_location":
                    spec_calls.append((path.name, ast.unparse(node.args[0])))
    assert spec_calls == [("previous_context.py", "'gate_source'")]


@pytest.mark.parametrize("entry", ["aggregate.py", "followup_round.py"])
def test_cli_help_outside_checkout_without_pythonpath(entry, tmp_path):
    env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    result = subprocess.run(
        [sys.executable, str(AGGREGATOR / entry), "--help"],
        cwd=tmp_path, env=env, capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    assert f"usage: {entry}" in result.stdout


def test_isolated_aggregate_and_direct_decision_loads_are_equivalent(tmp_path: Path):
    isolated = tmp_path
    (isolated / ".github" / "actions" / "gate-aggregator").mkdir(parents=True)
    (isolated / "scripts").mkdir()
    for source in AGGREGATOR.glob("*.py"):
        shutil.copy2(source, isolated / ".github" / "actions" / "gate-aggregator" / source.name)
    shutil.copy2(ROOT / "scripts" / "scrub_outbound.py", isolated / "scripts" / "scrub_outbound.py")

    check = r'''
import dataclasses
import importlib.util
import json
import sys
from pathlib import Path
root = Path.cwd()
base = root / ".github/actions/gate-aggregator"
spec = importlib.util.spec_from_file_location("direct_decision_entry", base / "decision.py")
direct = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = direct
spec.loader.exec_module(direct)
spec = importlib.util.spec_from_file_location("aggregate_entry", base / "aggregate.py")
aggregate = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = aggregate
spec.loader.exec_module(aggregate)
import aggregate as canonical_aggregate
import aggregate_models as models
import convergence
import convergence_contract
import followup_round
import gate_action
assert followup_round._load_aggregate() is canonical_aggregate
assert canonical_aggregate._CARRY is aggregate._CARRY
assert aggregate._CONVERGENCE is direct._CONVERGENCE is convergence
assert aggregate._GATE_ACTION is direct._GATE_ACTION is convergence_contract._GATE_ACTION is gate_action
assert convergence.ReceiptValidationError is convergence_contract.ReceiptValidationError
assert sys.path.count(str(base)) == 1
# The two explicit file-path entries are caller-owned; their dependencies are not.
for name, module in tuple(sys.modules.items()):
    file = getattr(module, "__file__", None)
    if file and Path(file).parent == base and name not in {"direct_decision_entry", "aggregate_entry"}:
        assert name == Path(file).stem, (name, file)
assert direct.Identity is aggregate.Identity is models.Identity
assert direct.Outcome is aggregate.Outcome is models.Outcome
assert aggregate._ACTIVE_PUBLISH_BUDGET is models._ACTIVE_PUBLISH_BUDGET
identity = aggregate.Identity(repository_id=17, head_sha="a" * 40, run_id=23, run_attempt=2, pr=5)
kwargs = dict(
    quality_result="success", primary_result="cancelled", runner="self",
    is_draft=False, review_expected=True, audit=None, audit_error="fixture missing",
    identity=identity, pr_author="reviewer",
)
from_aggregate = aggregate.evaluate(**kwargs)
from_decision = direct.evaluate(**kwargs)
assert type(from_aggregate) is type(from_decision) is aggregate.Outcome
assert json.dumps(dataclasses.asdict(from_aggregate), sort_keys=True, separators=(",", ":")).encode() == json.dumps(dataclasses.asdict(from_decision), sort_keys=True, separators=(",", ":")).encode()
terminal_kwargs = dict(
    repository="owner/repo", identity=identity, quality_result="success",
    primary_result="cancelled", review_expected=True, is_draft=False,
    runner="self",
)
aggregate_terminal = aggregate.build_terminal_envelope(outcome=from_aggregate, **terminal_kwargs)
decision_terminal = direct.build_terminal_envelope(outcome=from_decision, **terminal_kwargs)
assert json.dumps(aggregate_terminal, sort_keys=True, separators=(",", ":")).encode() == json.dumps(decision_terminal, sort_keys=True, separators=(",", ":")).encode()
'''
    completed = subprocess.run(
        [sys.executable, "-I", "-c", check], cwd=isolated, text=True, capture_output=True,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
