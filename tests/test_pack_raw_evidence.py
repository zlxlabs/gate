import hashlib
import io
import os
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/pack_raw_evidence.py"
ARCHIVE = "raw-evidence.tar.gz"
SIDECAR = "review-primary-z/attempts/attempt-codex.1_x-y/final-result.json"


def cli(*args):
    return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True, timeout=20)


def test_pack_is_sorted_and_identical_after_metadata_changes(tmp_path):
    src = tmp_path / "scrubbed"
    paths = {
        SIDECAR: b'{"ok":true}\n',
        "z/another/attempts/attempt-sol/final-result.json": b"nested, not a sidecar",
        "z/attempts/attempt-invalid+/final-result.json": b"invalid reviewer, not a sidecar",
        ".hidden": b"\x00\xff",
        f"notes/{'证' * 50}.txt": b"long Unicode path\n",
    }
    for name, data in paths.items():
        path = src / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        os.utime(path, (10, 10))
    archives = []
    for dest in (tmp_path / "first", tmp_path / "second"):
        packed = cli("pack", "--src", src, "--dest", dest)
        assert packed.returncode == 0, packed.stderr
        assert {p.relative_to(dest).as_posix() for p in dest.rglob("*") if p.is_file()} == {ARCHIVE, SIDECAR}
        assert (dest / SIDECAR).read_bytes() == paths[SIDECAR]
        archives.append((dest / ARCHIVE).read_bytes())
        for name in paths:
            (src / name).chmod(0o755)
            os.utime(src / name, (20, 20))
    assert archives[0] == archives[1]
    assert hashlib.sha256(archives[0]).digest() == hashlib.sha256(archives[1]).digest()
    assert archives[0][3] & 8 == 0  # No gzip filename.
    assert archives[0][4:8] == b"\0" * 4  # Gzip mtime.
    with tarfile.open(fileobj=io.BytesIO(archives[0]), mode="r:gz") as archive:
        assert archive.getnames() == sorted(paths)
        for member in archive:
            assert (member.mtime, member.uid, member.gid, member.uname, member.gname, member.mode) == (0, 0, 0, "", "", 0o644)
            assert archive.extractfile(member).read() == paths[member.name]
    verified = cli("verify-readback", "--staged", src, "--readback", dest)
    assert verified.returncode == 0, verified.stderr


def test_archive_end_marker_can_cross_a_tar_record_boundary(tmp_path):
    src, dest = tmp_path / "scrubbed", tmp_path / "readback"
    src.mkdir()
    # Header plus 18 data blocks leave only one block in the first tar record.
    (src / "file.txt").write_bytes(b"x" * (18 * tarfile.BLOCKSIZE))
    packed = cli("pack", "--src", src, "--dest", dest)
    assert packed.returncode == 0, packed.stderr
    verified = cli("verify-readback", "--staged", src, "--readback", dest)
    assert verified.returncode == 0, verified.stderr


@pytest.mark.parametrize("fault", [None, "missing gzip", "truncated gzip", "extra object", "missing sidecar"])
def test_readback_object_inventory_and_gzip_trailer(tmp_path, fault):
    src = tmp_path / "scrubbed"
    src.mkdir()
    if fault == "missing sidecar":
        (src / SIDECAR).parent.mkdir(parents=True)
        (src / SIDECAR).write_bytes(b"{}")
    dest = tmp_path / "readback"
    packed = cli("pack", "--src", src, "--dest", dest)
    assert packed.returncode == 0, packed.stderr
    (dest / "archive-manifest-v1.json").write_bytes(b"{}")
    tar_path = dest / ARCHIVE
    if fault == "missing gzip":
        tar_path.unlink()
    elif fault == "truncated gzip":
        tar_path.write_bytes(tar_path.read_bytes()[:-1])
    elif fault == "extra object":
        (dest / "extra.txt").touch()
    elif fault == "missing sidecar":
        (dest / SIDECAR).unlink()
    verified = cli("verify-readback", "--staged", src, "--readback", dest)
    assert (verified.returncode == 0) is (fault is None), verified.stderr
    assert not list(tmp_path.glob("raw-evidence-verify-*"))


@pytest.mark.parametrize(("name", "kind", "payload", "error"), [
    ("../outside", tarfile.REGTYPE, b"abc", "unsafe archive member"),
    ("/outside", tarfile.REGTYPE, b"abc", "unsafe archive member"),
    ("file.txt", tarfile.SYMTYPE, b"", "unsafe archive member"),
    ("file.txt", tarfile.LNKTYPE, b"", "unsafe archive member"),
    ("file.txt", tarfile.CHRTYPE, b"", "unsafe archive member"),
    ("file.txt", tarfile.REGTYPE, b"xbc", "archive member bytes differ"),
    ("file.txt", tarfile.REGTYPE, b"abcd", "unexpected archive member or size"),
    ("extra.txt", tarfile.REGTYPE, b"abc", "unexpected archive member or size"),
    (None, tarfile.REGTYPE, b"", "archive is missing 1 staged file"),
])
def test_readback_rejects_invalid_tar_members(tmp_path, name, kind, payload, error):
    src, dest = tmp_path / "scrubbed", tmp_path / "readback"
    src.mkdir()
    dest.mkdir()
    (src / "file.txt").write_bytes(b"abc")
    with tarfile.open(dest / ARCHIVE, mode="w:gz") as archive:
        if name is not None:
            member = tarfile.TarInfo(name)
            member.type = kind
            member.size = len(payload)
            archive.addfile(member, io.BytesIO(payload))
    verified = cli("verify-readback", "--staged", src, "--readback", dest)
    assert verified.returncode != 0
    assert error in verified.stderr
    assert (src / "file.txt").read_bytes() == b"abc"
    assert not list(tmp_path.glob("raw-evidence-verify-*"))
