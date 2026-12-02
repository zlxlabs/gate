"""Run legacy quality's uv pytest command with the caller's declared dev extra."""

import argparse
from pathlib import Path
import re
import subprocess
import sys
import tomllib


DEPENDENCY_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
PYTEST_EXECUTABLE = re.compile(rb"(?<![\w.-])pytest(?![\w./-])")


def declares_pytest(requirements):
    for requirement in requirements:
        # Dependency groups can also contain {include-group = "..."} entries.
        if isinstance(requirement, str):
            name = DEPENDENCY_NAME.match(requirement.lstrip())
            if name and re.sub(r"[-_.]+", "-", name[0]).lower() == "pytest":
                return True
    return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--junitxml", required=True)
    args = parser.parse_args()

    try:
        with Path("pyproject.toml").open("rb") as config:
            pyproject = tomllib.load(config)
    except (FileNotFoundError, tomllib.TOMLDecodeError, UnicodeDecodeError):
        # Let uv report missing/syntactically invalid project metadata itself.
        pyproject = {}

    project = pyproject.get("project", {})
    base_declares_pytest = declares_pytest(project.get("dependencies", [])) or any(
        declares_pytest(group) for group in pyproject.get("dependency-groups", {}).values()
    )
    extras = sorted(
        extra for extra, requirements in project.get("optional-dependencies", {}).items()
        if DEPENDENCY_NAME.fullmatch(extra) and declares_pytest(requirements)
    )
    command = ["uv", "run"]
    if Path("uv.lock").is_file():
        command.append("--frozen")
    if not base_declares_pytest and "dev" in extras:
        command.extend(["--extra", "dev"])
    command.extend(["pytest", "-q", f"--junitxml={args.junitxml}"])

    result = subprocess.run(command, stderr=subprocess.PIPE)
    sys.stderr.buffer.write(result.stderr)
    if result.returncode and any(
        PYTEST_EXECUTABLE.search(line)
        and (b"Failed to spawn:" in line or b"No such file or directory" in line)
        for line in result.stderr.splitlines()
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
