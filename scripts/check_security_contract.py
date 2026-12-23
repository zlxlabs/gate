#!/usr/bin/env python3
"""Validate tracked security contracts from Git's index, without opening worktree paths."""
import subprocess
import sys


class InvalidContract(ValueError):
    pass


def validate_glob(pattern: str) -> None:
    """Reject malformed character classes and dangling escapes in a path glob."""
    i = 0
    while i < len(pattern):
        if pattern[i] == "\\":
            i += 1
            if i == len(pattern):
                raise InvalidContract("dangling escape")
        elif pattern[i] == "[":
            end = i + 1
            if end < len(pattern) and pattern[end] in "!^":
                end += 1
            start = end
            while end < len(pattern) and pattern[end] != "]":
                end += 1
            if end == len(pattern) or end == start:
                raise InvalidContract("invalid character class")
            i = end
        i += 1


def check() -> None:
    paths = (b"THREAT-MODEL.md", b".gate/security-review-paths")
    listing = subprocess.run(
        [b"git", b"ls-files", b"-s", b"-z", b"--", *paths],
        check=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    ).stdout
    for record in listing.split(b"\0"):
        if not record:
            continue
        meta, path = record.split(b"\t", 1)
        mode, oid, stage = meta.split(b" ")
        if mode not in (b"100644", b"100755") or stage != b"0":
            raise InvalidContract("contract is not a regular file")
        blob = subprocess.run(
            [b"git", b"cat-file", b"blob", oid], check=True,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        ).stdout
        try:
            text = blob.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise InvalidContract("contract is not UTF-8") from exc
        if path == paths[1]:
            rules = [line.strip() for line in text.splitlines()
                     if line.strip() and not line.lstrip().startswith("#")]
            if not rules:
                raise InvalidContract("glob list is empty")
            for rule in rules:
                validate_glob(rule)


def main() -> int:
    try:
        check()
    except InvalidContract:
        print("security_contract_invalid", file=sys.stderr)
        return 1
    except (subprocess.CalledProcessError, OSError):
        print("security_contract_unavailable", file=sys.stderr)
        return 2
    print("security_contract_valid")
    return 0


if __name__ == "__main__":
    sys.exit(main())
