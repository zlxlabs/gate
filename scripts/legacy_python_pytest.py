"""Run legacy quality's uv pytest command with the caller's declared dev extra."""

import argparse
from pathlib import Path
import re
import subprocess
import sys

try:
    import tomllib
except ImportError:
    tomllib = None


DEPENDENCY_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
ANSI_CSI = re.compile(rb"\x1b\[[0-?]*[ -/]*[@-~]")
PYTEST_SPAWN_ERROR = re.compile(rb"(?:error: )?Failed to spawn: (?:`pytest`|pytest)")


def normalize_name(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def declares_pytest(requirements):
    for requirement in requirements:
        # Dependency groups can also contain {include-group = "..."} entries.
        if isinstance(requirement, str):
            name = DEPENDENCY_NAME.match(requirement.lstrip())
            if name and normalize_name(name[0]) == "pytest":
                return True
    return False


def pytest_declarations():
    if tomllib is None:
        return False, []
    try:
        with Path("pyproject.toml").open("rb") as config:
            pyproject = tomllib.load(config)
    except (FileNotFoundError, tomllib.TOMLDecodeError, UnicodeDecodeError):
        # Let uv report missing/syntactically invalid project metadata itself.
        return False, []

    project = pyproject.get("project", {})
    groups = pyproject.get("dependency-groups", {})
    tool = pyproject.get("tool", {})
    if not all(isinstance(table, dict) for table in (project, groups, tool)):
        return False, []

    dependencies = project.get("dependencies", [])
    optional = project.get("optional-dependencies", {})
    uv = tool.get("uv", {})
    if not isinstance(optional, dict) or not isinstance(uv, dict):
        return False, []
    # Leave malformed dependency metadata to uv instead of guessing flags.
    if not all(
        isinstance(requirements, list) and all(isinstance(item, str) for item in requirements)
        for requirements in (dependencies, *optional.values())
    ) or not all(
        isinstance(requirements, list) and all(
            isinstance(item, str)
            or (isinstance(item, dict) and len(item) == 1 and isinstance(item.get("include-group"), str))
            for item in requirements
        )
        for requirements in groups.values()
    ):
        return False, []

    groups = {normalize_name(name): requirements for name, requirements in groups.items()}
    default_groups = uv.get("default-groups", ["dev"])
    if default_groups == "all":
        pending = list(groups)
    elif isinstance(default_groups, list) and all(isinstance(name, str) for name in default_groups):
        pending = [normalize_name(name) for name in default_groups]
    else:
        return False, []

    base_declares_pytest = declares_pytest(dependencies)
    visited = set()
    # Included groups are active too; uv itself reports any include cycles.
    while pending and not base_declares_pytest:
        name = pending.pop()
        if name in visited:
            continue
        visited.add(name)
        requirements = groups.get(name, [])
        base_declares_pytest = declares_pytest(requirements)
        pending.extend(
            normalize_name(item["include-group"]) for item in requirements if isinstance(item, dict)
        )

    extras = sorted(
        extra for extra, requirements in optional.items()
        if DEPENDENCY_NAME.fullmatch(extra) and declares_pytest(requirements)
    )
    return base_declares_pytest, extras


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--junitxml", required=True)
    args = parser.parse_args()

    base_declares_pytest, extras = pytest_declarations()
    command = ["uv", "run"]
    if Path("uv.lock").is_file():
        command.append("--frozen")
    if not base_declares_pytest and any(normalize_name(extra) == "dev" for extra in extras):
        command.extend(["--extra", "dev"])
    command.extend(["pytest", "-q", f"--junitxml={args.junitxml}"])

    result = subprocess.run(command, stderr=subprocess.PIPE)
    sys.stderr.buffer.write(result.stderr)
    if result.returncode and not Path(args.junitxml).is_file() and any(
        PYTEST_SPAWN_ERROR.fullmatch(ANSI_CSI.sub(b"", line)) for line in result.stderr.splitlines()
    ):
        if not result.stderr.endswith(b"\n"):
            sys.stderr.buffer.write(b"\n")
        sys.stderr.buffer.flush()
        reason = "optional-extra-only" if extras and not base_declares_pytest else "not-declared"
        print(
            f"::error::GATE-LEGACY-PYTEST-MISSING reason={reason} extras={','.join(extras) or 'none'} "
            "hint=declare pytest under [dependency-groups].dev or [project.optional-dependencies].dev, "
            "or provide scripts/gate-quality",
            file=sys.stderr,
        )

    # subprocess represents signals as -N; the shell termination recorder needs 128+N.
    return 128 - result.returncode if result.returncode < 0 else result.returncode


if __name__ == "__main__":
    sys.exit(main())
