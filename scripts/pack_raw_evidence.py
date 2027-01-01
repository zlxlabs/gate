#!/usr/bin/env python3
"""Pack scrubbed primary review evidence and verify its archive readback."""

import argparse
import gzip
import hashlib
import re
import shutil
import tarfile
from pathlib import Path
from tempfile import TemporaryDirectory

ARCHIVE = "raw-evidence.tar.gz"
MANIFEST = "archive-manifest-v1.json"
SIDECAR = re.compile(r"[^/]+/attempts/attempt-[A-Za-z0-9._-]+/final-result\.json")


def regular_files(root: Path) -> dict[str, Path]:
    if root.is_symlink() or not root.is_dir():
        raise ValueError(f"not an evidence directory: {root}")
    files = {}
    pending = [root]
    while pending:
        for path in pending.pop().iterdir():
            if not path.is_symlink():
                if path.is_dir():
                    pending.append(path)
                    continue
                if path.is_file():
                    files[path.relative_to(root).as_posix()] = path
                    continue
            raise ValueError(f"unsupported evidence path: {path}")
    return files


def pack(src: Path, dest: Path) -> None:
    files = regular_files(src)
    dest.mkdir(exist_ok=True)
    if any(dest.iterdir()):
        raise ValueError(f"packing destination is not empty: {dest}")
    with (dest / ARCHIVE).open("xb") as output:
        with gzip.GzipFile(filename="", mode="wb", fileobj=output, mtime=0) as compressed:
            with tarfile.open(fileobj=compressed, mode="w") as archive:
                for name, path in sorted(files.items()):
                    # TarInfo starts with zero IDs/time, empty owner names and mode 0644.
                    member = tarfile.TarInfo(name)
                    member.size = path.stat().st_size
                    with path.open("rb") as source:
                        archive.addfile(member, source)
                    if SIDECAR.fullmatch(name):
                        sidecar = dest / name
                        sidecar.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copyfile(path, sidecar)


def fingerprint(path: Path) -> tuple[int, bytes]:
    with path.open("rb") as stream:
        return path.stat().st_size, hashlib.file_digest(stream, "sha256").digest()


def verify_readback(staged: Path, readback: Path) -> None:
    originals = regular_files(staged)
    sidecars = {name for name in originals if SIDECAR.fullmatch(name)}
    objects = regular_files(readback)
    objects.pop(MANIFEST, None)
    if objects.keys() != sidecars | {ARCHIVE}:
        raise ValueError("readback object inventory differs from archive and expected sidecars")
    for name in sorted(sidecars):
        if objects[name].read_bytes() != originals[name].read_bytes():
            raise ValueError(f"sidecar bytes differ: {name!r}")

    pending = {name: fingerprint(path) for name, path in originals.items()}
    with TemporaryDirectory(prefix="raw-evidence-verify-", dir=readback.parent) as verify_dir:
        with gzip.open(objects[ARCHIVE], "rb") as compressed:
            with tarfile.open(fileobj=compressed, mode="r:") as archive:
                for member in archive:
                    name = member.name
                    if (
                        name.startswith("/") or ".." in name.split("/")
                        or member.type != tarfile.REGTYPE or member.sparse is not None
                    ):
                        raise ValueError(f"unsafe archive member: {name!r}")
                    if name not in pending or member.size != pending[name][0]:
                        raise ValueError(f"unexpected archive member or size: {name!r}")
                    target = Path(verify_dir) / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with archive.extractfile(member) as source, target.open("xb") as output:
                        shutil.copyfileobj(source, output)
                    if fingerprint(target) != pending.pop(name):
                        raise ValueError(f"archive member bytes differ: {name!r}")
                # Tar iteration stops at the end marker. Check the padding and read
                # through the gzip trailer so truncation/CRC failures cannot pass.
                compressed.seek(archive.offset)
                end_marker_size = 2 * tarfile.BLOCKSIZE
                max_padding = end_marker_size + tarfile.RECORDSIZE - tarfile.BLOCKSIZE
                padding = compressed.read(max_padding + 1)
                if (
                    not end_marker_size <= len(padding) <= max_padding
                    or len(padding) % tarfile.BLOCKSIZE or any(padding)
                ):
                    raise ValueError("invalid tar end padding")
    if pending:
        raise ValueError(f"archive is missing {len(pending)} staged file(s)")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    packing = commands.add_parser("pack", help="stage a deterministic archive and its sidecars")
    packing.add_argument("--src", type=Path, required=True)
    packing.add_argument("--dest", type=Path, required=True)
    verification = commands.add_parser("verify-readback", help="compare downloaded evidence with the scrubbed tree")
    verification.add_argument("--staged", type=Path, required=True)
    verification.add_argument("--readback", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "pack":
        pack(args.src, args.dest)
    else:
        verify_readback(args.staged, args.readback)


if __name__ == "__main__":
    main()
