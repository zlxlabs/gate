"""red-on-base-result/v1 mapping and insufficient_code (K2 §1.2 / §1.3)."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
jsonschema = pytest.importorskip("jsonschema")

from scripts.red_on_base_result import load_tree_dir, map_junit_case, parse_junit, synthesize

REPO = Path(__file__).resolve().parent.parent
SCHEMA = json.loads((REPO / "docs/red-on-base-result-v1.schema.json").read_text())
FIXTURES = REPO / "tests" / "fixtures" / "red_on_base"
C_SHA, T_SHA, C_TREE, T_TREE = "c" * 40, "d" * 40, "e" * 40, "f" * 40


def _junit(mod: str, tmp: Path) -> Path:
    work = tmp / "work"
    work.mkdir(parents=True)
    shutil.copy(FIXTURES / f"{mod}.py", work / "mod.py")
    xml = tmp / f"{mod}.xml"
    subprocess.run(
        [sys.executable, "-m", "pytest", "mod.py", f"--junitxml={xml}", "-q", "-p", "no:cacheprovider"],
        cwd=work, check=False, capture_output=True, text=True,
    )
    assert xml.is_file(), f"pytest did not write junit for {mod}"
    return xml


def _tree(dir_: Path, *, role: str, sha: str, tree: str, junit: Path | None = None, step: str = "", pytest_exit: str = "0") -> None:
    dir_.mkdir(parents=True, exist_ok=True)
    (dir_ / "role").write_text(role, encoding="utf-8")
    (dir_ / "actual_sha").write_text(sha, encoding="utf-8")
    (dir_ / "actual_tree").write_text(tree, encoding="utf-8")
    (dir_ / "step_insufficient").write_text(step, encoding="utf-8")
    (dir_ / "pytest_exit").write_text(pytest_exit, encoding="utf-8")
    (dir_ / "shell.jsonl").write_text("", encoding="utf-8")
    if junit is not None:
        shutil.copy(junit, dir_ / "junit.xml")


def _synth(contrast: Path, tip: Path, *, shell_files: list[str] | None = None):
    return synthesize(
        dispatch_id="dlg-test", run_id=1, run_attempt=1,
        contrast_sha=C_SHA, tip_sha=T_SHA, contrast_tree=C_TREE, tip_tree=T_TREE,
        pytest_files=["mod.py"], shell_files=shell_files or [],
        contrast=load_tree_dir(contrast), tip=load_tree_dir(tip),
    )


def _shell_case(case_id: str) -> dict[str, str | None]:
    return {"id": case_id, "status": "pass", "fail_kind": None, "channel": "shell"}


def _write_shell_cases(tree: Path, case_ids: list[str]) -> None:
    (tree / "shell.jsonl").write_text(
        "".join(json.dumps(_shell_case(case_id)) + "\n" for case_id in case_ids),
        encoding="utf-8",
    )


def test_pytest_junit_class_ids_survive_synthesis(tmp_path):
    (tmp_path / "mod.py").write_text(
        "class TestOld:\n"
        "    def test_shared(self): pass\n\n"
        "class TestNew:\n"
        "    def test_shared(self): pass\n\n"
        "class TestOuter:\n"
        "    class TestInner:\n"
        "        def test_shared(self): pass\n\n"
        "def test_top(): pass\n",
        encoding="utf-8",
    )
    expected_ids = {
        "xunit2": [
            "mod.TestOld::test_shared", "mod.TestNew::test_shared",
            "mod.TestOuter.TestInner::test_shared", "mod::test_top",
        ],
        "xunit1": [
            "mod.py::TestOld::test_shared", "mod.py::TestNew::test_shared",
            "mod.py::TestOuter::TestInner::test_shared", "mod.py::test_top",
        ],
    }
    for family, ids in expected_ids.items():
        xml = tmp_path / f"{family}.xml"
        subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--rootdir=.",
             "-o", f"junit_family={family}", f"--junitxml={xml}", "mod.py"],
            cwd=tmp_path, check=True, capture_output=True, text=True,
        )
        raw_cases = list(ET.parse(xml).getroot().iter("testcase"))
        assert sorted((el.attrib["classname"], el.attrib["name"]) for el in raw_cases) == [
            ("mod", "test_top"), ("mod.TestNew", "test_shared"),
            ("mod.TestOld", "test_shared"), ("mod.TestOuter.TestInner", "test_shared"),
        ]
        assert [el.get("file") for el in raw_cases] == ["mod.py" if family == "xunit1" else None] * 4

        c, t = tmp_path / "c", tmp_path / "t"
        _tree(c, role="contrast", sha=C_SHA, tree=C_TREE, junit=xml)
        _tree(t, role="tip", sha=T_SHA, tree=T_TREE, junit=xml)
        doc = _synth(c, t)
        jsonschema.validate(doc, SCHEMA)
        assert doc["evidence_status"] == "complete"
        for tree in doc["trees"].values():
            assert sorted(case["id"] for case in tree["cases"]) == sorted(ids)


def _body_import_mod() -> str:
    return (
        "class TestOld:\n"
        "    def test_shared(self):\n"
        "        import definitely_missing_red_on_base_mod\n\n"
        "class TestNew:\n"
        "    def test_shared(self):\n"
        "        raise ImportError(\"cannot import name 'x' from 'y'\")\n\n"
        "def test_assert():\n"
        "    assert False, \"boom\"\n\n"
        "def test_pass():\n"
        "    assert True\n"
    )


def test_call_stage_import_is_error_not_assertion(tmp_path):
    """A missing import inside the test body is error/import, not a red-on-base hit."""
    (tmp_path / "mod.py").write_text(_body_import_mod(), encoding="utf-8")
    by_family = {}
    for family in ("xunit1", "xunit2"):
        xml = tmp_path / f"{family}.xml"
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--rootdir=.",
             "-o", f"junit_family={family}", f"--junitxml={xml}", "mod.py"],
            cwd=tmp_path, check=False, capture_output=True, text=True,
        )
        assert proc.returncode != 0 and xml.is_file()
        raw = list(ET.parse(xml).getroot().iter("testcase"))
        failures = [child for el in raw if (child := el.find("failure")) is not None]
        assert len(failures) == 3 and all(child.get("type") is None for child in failures)
        cases = {case["id"]: case for case in parse_junit(xml)}
        class_prefix = "mod.py::" if family == "xunit1" else "mod."
        func_prefix = "mod.py::" if family == "xunit1" else "mod::"
        by_family[family] = cases
        assert set(cases) == {
            f"{class_prefix}TestOld::test_shared", f"{class_prefix}TestNew::test_shared",
            f"{func_prefix}test_assert", f"{func_prefix}test_pass",
        }
        for case_id in (f"{class_prefix}TestOld::test_shared", f"{class_prefix}TestNew::test_shared"):
            assert cases[case_id]["status"] == "error" and cases[case_id]["fail_kind"] == "import"
        assert cases[f"{func_prefix}test_assert"] == {
            "id": f"{func_prefix}test_assert", "status": "fail", "fail_kind": "assertion", "channel": "pytest",
        }
        assert cases[f"{func_prefix}test_pass"]["status"] == "pass"
    assert by_family["xunit1"]["mod.py::TestOld::test_shared"]["message"].startswith("ModuleNotFoundError:")
    assert "definitely_missing_red_on_base_mod" in by_family["xunit1"]["mod.py::TestOld::test_shared"]["message"]
    assert by_family["xunit2"]["mod.TestNew::test_shared"]["message"].startswith("ImportError:")

    c, t, out = tmp_path / "c", tmp_path / "t", tmp_path / "result.json"
    _tree(c, role="contrast", sha=C_SHA, tree=C_TREE, junit=tmp_path / "xunit1.xml", pytest_exit="1")
    _tree(t, role="tip", sha=T_SHA, tree=T_TREE, junit=tmp_path / "xunit2.xml", pytest_exit="1")
    subprocess.run(
        [sys.executable, str(REPO / "scripts" / "red_on_base_result.py"),
         "--dispatch-id", "dlg-import", "--run-id", "1", "--run-attempt", "1",
         "--contrast-sha", C_SHA, "--tip-sha", T_SHA, "--contrast-tree", C_TREE, "--tip-tree", T_TREE,
         "--pytest-files", '["mod.py"]', "--shell-files", "[]",
         "--contrast-dir", str(c), "--tip-dir", str(t), "--out", str(out)],
        check=True, capture_output=True, text=True,
    )
    raw_bytes = out.read_bytes()
    doc = json.loads(raw_bytes)
    jsonschema.validate(doc, SCHEMA)
    assert doc["evidence_status"] == "complete" and "insufficient_code" not in doc
    contrast = {case["id"]: case for case in doc["trees"]["contrast"]["cases"]}
    tip = {case["id"]: case for case in doc["trees"]["tip"]["cases"]}
    assert contrast["mod.py::TestOld::test_shared"]["fail_kind"] == "import"
    assert tip["mod.TestNew::test_shared"]["fail_kind"] == "import"
    assert b'"fail_kind": "import"' in raw_bytes
    assert b"definitely_missing_red_on_base_mod" in raw_bytes
    assert not any(
        case["status"] == "fail" and case["fail_kind"] == "assertion" and "test_shared" in case["id"]
        for case in (*contrast.values(), *tip.values())
    )


@pytest.mark.parametrize(
    ("failure_type", "message", "expect"),
    [
        ("builtins.ModuleNotFoundError", "assert 1 == 2", "import"),
        ("ImportError", "boom", "import"),
        ("pkg.errors.ImportError", "boom", "import"),
        ("", "ModuleNotFoundError: No module named 'x'", "import"),
        ("", "ImportError: cannot import name 'x'", "import"),
        ("AssertionError", "ImportError: mentioned only in the traceback body", "assertion"),
        ("", "AssertionError: ImportError appears after the colon", "assertion"),
        ("", "E   ImportError: only inside the traceback", "assertion"),
    ],
)
def test_failure_classification_uses_declared_type_else_message_head(failure_type, message, expect):
    attrs = {"classname": "mod.TestOld", "name": "test_shared", "file": "mod.py"}
    el = ET.Element("testcase", attrs)
    failure_attrs = {"message": message}
    if failure_type:
        failure_attrs["type"] = failure_type
    failure = ET.SubElement(el, "failure", failure_attrs)
    failure.text = "Traceback: ImportError: No module named 'from_the_body'"
    case = map_junit_case(el)
    assert case["id"] == "mod.py::TestOld::test_shared"
    if expect == "import":
        assert case["status"] == "error" and case["fail_kind"] == "import"
    else:
        assert case == {"id": case["id"], "status": "fail", "fail_kind": "assertion", "channel": "pytest"}


def test_map_junit_case_matches_classname_module_path():
    examples = [
        ("tests/sub/test_x.py", "sub.test_x", "tests/sub/test_x.py::test_shared"),
        ("tests/test_subject.py", "tests.test_subject_other.TestOld", "tests/test_subject.py::test_shared"),
        ("tests/test_subject.py", "", "tests/test_subject.py::test_shared"),
        ("", "", "test_shared"),
        ("tests/test_subject.py", "tests.test_subject.TestOld", "tests/test_subject.py::TestOld::test_shared"),
        ("./tests/test_subject.py", "tests.test_subject.TestOld", "./tests/test_subject.py::TestOld::test_shared"),
        ("tests/sub/test_x.py", "sub.test_x.TestOld", "tests/sub/test_x.py::TestOld::test_shared"),
    ]
    for file, classname, expected_id in examples:
        el = ET.Element("testcase", name="test_shared", file=file, classname=classname)
        assert map_junit_case(el)["id"] == expected_id


def test_zero_cases_even_when_step_exits_zero(tmp_path):
    xml = _junit("empty_mod", tmp_path / "empty")
    assert parse_junit(xml) == []
    _tree(tmp_path / "c", role="contrast", sha=C_SHA, tree=C_TREE, junit=xml, pytest_exit="0")
    _tree(tmp_path / "t", role="tip", sha=T_SHA, tree=T_TREE, junit=xml, pytest_exit="0")
    doc = _synth(tmp_path / "c", tmp_path / "t")
    jsonschema.validate(doc, SCHEMA)
    assert doc["evidence_status"] == "insufficient"
    assert doc["insufficient_code"] == "zero_cases"


@pytest.mark.parametrize("role", ["contrast", "tip"])
@pytest.mark.parametrize(
    "actual_ids",
    [[], ["tests/test_shell.sh", "tests/test_shell.sh"], ["tests/test_shell.sh", "tests/extra.sh"]],
    ids=["missing", "duplicate", "undeclared-extra"],
)
def test_shell_manifest_mismatch_is_insufficient(tmp_path, role, actual_ids):
    c, t = tmp_path / "c", tmp_path / "t"
    _tree(c, role="contrast", sha=C_SHA, tree=C_TREE)
    _tree(t, role="tip", sha=T_SHA, tree=T_TREE)
    _write_shell_cases(c if role == "contrast" else t, actual_ids)
    _write_shell_cases(t if role == "contrast" else c, ["tests/test_shell.sh"])

    doc = _synth(c, t, shell_files=["tests/test_shell.sh"])

    jsonschema.validate(doc, SCHEMA)
    assert doc["evidence_status"] == "insufficient"
    assert doc["insufficient_code"] == "artifact_missing"


def test_duplicate_shell_manifest_is_insufficient(tmp_path):
    c, t = tmp_path / "c", tmp_path / "t"
    _tree(c, role="contrast", sha=C_SHA, tree=C_TREE)
    _tree(t, role="tip", sha=T_SHA, tree=T_TREE)
    for tree in (c, t):
        _write_shell_cases(tree, ["tests/test_shell.sh"])

    doc = _synth(c, t, shell_files=["tests/test_shell.sh", "tests/test_shell.sh"])

    jsonschema.validate(doc, SCHEMA)
    assert doc["evidence_status"] == "insufficient"
    assert doc["insufficient_code"] == "artifact_missing"


def test_timeout_takes_priority_over_unexecuted_shell_manifest(tmp_path):
    c, t = tmp_path / "c", tmp_path / "t"
    _tree(c, role="contrast", sha=C_SHA, tree=C_TREE, step="timeout")
    _tree(t, role="tip", sha=T_SHA, tree=T_TREE)

    doc = _synth(c, t, shell_files=["tests/test_shell.sh"])

    jsonschema.validate(doc, SCHEMA)
    assert doc["evidence_status"] == "insufficient"
    assert doc["insufficient_code"] == "timeout"


def test_matching_shell_manifest_is_complete(tmp_path):
    c, t = tmp_path / "c", tmp_path / "t"
    _tree(c, role="contrast", sha=C_SHA, tree=C_TREE)
    _tree(t, role="tip", sha=T_SHA, tree=T_TREE)
    for tree in (c, t):
        _write_shell_cases(tree, ["tests/test_shell.sh"])

    doc = _synth(c, t, shell_files=["tests/test_shell.sh"])

    jsonschema.validate(doc, SCHEMA)
    assert doc["evidence_status"] == "complete"
    assert "insufficient_code" not in doc


def test_all_skipped(tmp_path):
    xml = _junit("skip_mod", tmp_path / "skip")
    cases = parse_junit(xml)
    assert cases and all(c["status"] == "skip" for c in cases)
    _tree(tmp_path / "c", role="contrast", sha=C_SHA, tree=C_TREE, junit=xml)
    _tree(tmp_path / "t", role="tip", sha=T_SHA, tree=T_TREE, junit=xml)
    doc = _synth(tmp_path / "c", tmp_path / "t")
    jsonschema.validate(doc, SCHEMA)
    assert doc["evidence_status"] == "insufficient"
    assert doc["insufficient_code"] == "all_skipped"


def test_contrast_failure_tip_pass_is_complete_assertion(tmp_path):
    fail_xml, pass_xml = _junit("fail_mod", tmp_path / "fail"), _junit("pass_mod", tmp_path / "pass")
    fail_cases, pass_cases = parse_junit(fail_xml), parse_junit(pass_xml)
    assert fail_cases == [{"id": fail_cases[0]["id"], "status": "fail", "fail_kind": "assertion", "channel": "pytest"}]
    assert pass_cases[0]["status"] == "pass" and fail_cases[0]["id"] == pass_cases[0]["id"]
    _tree(tmp_path / "c", role="contrast", sha=C_SHA, tree=C_TREE, junit=fail_xml)
    _tree(tmp_path / "t", role="tip", sha=T_SHA, tree=T_TREE, junit=pass_xml)
    doc = _synth(tmp_path / "c", tmp_path / "t")
    jsonschema.validate(doc, SCHEMA)
    assert doc["evidence_status"] == "complete" and "insufficient_code" not in doc
    hit = doc["trees"]["contrast"]["cases"][0]
    assert hit["status"] == "fail" and hit["fail_kind"] == "assertion"
    assert doc["trees"]["tip"]["cases"][0]["status"] == "pass"


def test_import_error_is_not_a_hit(tmp_path):
    xml = _junit("import_error_mod", tmp_path / "err")
    cases = parse_junit(xml)
    assert cases and all(c["status"] == "error" and c["fail_kind"] == "import" for c in cases)
    assert not any(c["status"] == "fail" and c["fail_kind"] == "assertion" for c in cases)
    _tree(tmp_path / "c", role="contrast", sha=C_SHA, tree=C_TREE, junit=xml)
    _tree(tmp_path / "t", role="tip", sha=T_SHA, tree=T_TREE, junit=_junit("pass_mod", tmp_path / "pass"))
    doc = _synth(tmp_path / "c", tmp_path / "t")
    jsonschema.validate(doc, SCHEMA)
    err = doc["trees"]["contrast"]["cases"][0]
    assert doc["evidence_status"] == "complete"
    assert err["status"] == "error" and err["fail_kind"] == "import"


def test_tree_mismatch(tmp_path):
    _tree(tmp_path / "c", role="contrast", sha=C_SHA, tree="0" * 40, junit=_junit("fail_mod", tmp_path / "fail"), step="tree_mismatch")
    _tree(tmp_path / "t", role="tip", sha=T_SHA, tree=T_TREE, junit=_junit("pass_mod", tmp_path / "pass"))
    doc = _synth(tmp_path / "c", tmp_path / "t")
    jsonschema.validate(doc, SCHEMA)
    assert doc["evidence_status"] == "insufficient"
    assert doc["insufficient_code"] == "tree_mismatch"


def test_insufficient_without_code_fails_schema(tmp_path):
    _tree(tmp_path / "c", role="contrast", sha=C_SHA, tree=C_TREE, junit=_junit("fail_mod", tmp_path / "fail"))
    _tree(tmp_path / "t", role="tip", sha=T_SHA, tree=T_TREE, junit=_junit("pass_mod", tmp_path / "pass"))
    doc = _synth(tmp_path / "c", tmp_path / "t")
    doc["evidence_status"] = "insufficient"
    doc.pop("insufficient_code", None)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(doc, SCHEMA)


@pytest.mark.parametrize("code", ["artifact_missing", "cancelled", "install_failed", "entry_missing"])
def test_insufficient_input_codes(tmp_path, code):
    _tree(tmp_path / "t", role="tip", sha=T_SHA, tree=T_TREE, junit=_junit("pass_mod", tmp_path / "p"))
    c = tmp_path / "c"
    if code != "artifact_missing":
        _tree(c, role="contrast", sha=C_SHA, tree=C_TREE, pytest_exit="1" if code == "install_failed" else "0")
        if code == "cancelled":
            (c / "cancelled").write_text("", encoding="utf-8")
        elif code == "entry_missing":
            (c / "pytest_requested").write_text("true", encoding="utf-8")
            (c / "entry_present").write_text("false", encoding="utf-8")
    doc = _synth(tmp_path / "x" if code == "artifact_missing" else c, tmp_path / "t")
    jsonschema.validate(doc, SCHEMA)
    assert doc["insufficient_code"] == code


ERROR_JUNIT = (
    '<?xml version="1.0" encoding="utf-8"?>\n'
    '<testsuites><testsuite name="gate">'
    '<testcase classname="newpkg" name="test_new"><error message="ModuleNotFoundError: No module named \'foo_new\'">Traceback …</error></testcase>'
    '<testcase classname="newpkg" name="test_pass"/>'
    '<testcase classname="newpkg" name="test_fail"><failure message="assert 1 == 2">assert 1 == 2</failure></testcase>'
    '<testcase classname="newpkg" name="test_skip"><skipped message="todo"/></testcase>'
    '</testsuite></testsuites>'
)


def test_error_case_message_survives_result_json_bytes(tmp_path):
    c, t, out = tmp_path / "c", tmp_path / "t", tmp_path / "result.json"
    for d, role, sha, tree in ((c, "contrast", C_SHA, C_TREE), (t, "tip", T_SHA, T_TREE)):
        _tree(d, role=role, sha=sha, tree=tree)
    (c / "junit.xml").write_text(ERROR_JUNIT, encoding="utf-8")
    subprocess.run(
        [sys.executable, str(REPO / "scripts" / "red_on_base_result.py"),
         "--dispatch-id", "dlg-msg", "--run-id", "1", "--run-attempt", "1",
         "--contrast-sha", C_SHA, "--tip-sha", T_SHA, "--contrast-tree", C_TREE, "--tip-tree", T_TREE,
         "--pytest-files", "[]", "--shell-files", "[]",
         "--contrast-dir", str(c), "--tip-dir", str(t), "--out", str(out)],
        check=True, capture_output=True, text=True,
    )
    raw = out.read_bytes()
    doc = json.loads(raw)
    jsonschema.validate(doc, SCHEMA)
    cases = doc["trees"]["contrast"]["cases"]
    err = next(x for x in cases if x["status"] == "error")
    assert err["fail_kind"] == "import"
    assert "No module named 'foo_new'" in err["message"]
    assert b"No module named 'foo_new'" in raw
    assert all("message" not in x for x in cases if x["status"] != "error")


def test_error_message_blank_attr_takes_first_body_line(tmp_path):
    xml = tmp_path / "body.xml"
    xml.write_text(
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<testsuites><testsuite name="gate">'
        '<testcase classname="m" name="t1"><error message="">\n   \n  ImportError: cannot import name \'boom\'\n  during collection\n</error></testcase>'
        '</testsuite></testsuites>',
        encoding="utf-8",
    )
    case = parse_junit(xml)[0]
    assert case["fail_kind"] == "import"
    assert case["message"] == "ImportError: cannot import name 'boom'"


def test_error_message_truncated_to_500_utf8_bytes(tmp_path):
    xml = tmp_path / "long.xml"
    long_msg = "中" * 200
    xml.write_text(
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<testsuites><testsuite name="gate">'
        '<testcase classname="m" name="t1"><error message="' + long_msg + '">body</error></testcase>'
        '</testsuite></testsuites>',
        encoding="utf-8",
    )
    msg = parse_junit(xml)[0]["message"]
    assert msg == "中" * 166  # 166×3=498 bytes fit; 167 would exceed 500
    assert len(msg.encode("utf-8")) <= 500
    assert msg.encode("utf-8").decode("utf-8") == msg


def _collection_error_junit(tmp: Path) -> Path:
    """Run real pytest on a module whose import fails at collection; junit is genuine."""
    work = tmp / "coll"
    work.mkdir()
    (work / "broken_import.py").write_text(
        "from foo_new import x\n\n\ndef test_one():\n    assert True\n", encoding="utf-8"
    )
    xml = tmp / "coll.xml"
    subprocess.run(
        [sys.executable, "-m", "pytest", "broken_import.py", f"--junitxml={xml}", "-q", "-p", "no:cacheprovider"],
        cwd=work, check=False, capture_output=True, text=True,
    )
    assert xml.is_file(), "pytest did not write junit for collection error"
    return xml


def test_collection_error_message_takes_import_body_line(tmp_path):
    xml = _collection_error_junit(tmp_path)
    case = parse_junit(xml)[0]
    assert case["status"] == "error" and case["fail_kind"] == "import"
    assert case["message"] == "ModuleNotFoundError: No module named 'foo_new'"
