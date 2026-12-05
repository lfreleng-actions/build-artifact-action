# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Fuzz the tar member checks 'unpack' runs before extracting anything.

The tar is untrusted input (scripts/unpack.py: "The artefact is
untrusted input"). read_members is to "Return every member of the tar
at tar_path without extracting any", turning the ValueError,
OverflowError and RecursionError tarfile raises on malformed headers
into fail(). scan_members is to "Fail on any unsafe member; return the
non-directory members by name", calling check_link_target, which is
to "Fail unless symlink name, pointing at target, stays inside the
root".

The contract checked here, for any input:

- read_members and scan_members raise nothing but ManifestError, and a
  refusal prints the one escaped '::error::' line fail() documents;
- read_members returns a list of the members tarfile reads from the
  same file, and refuses exactly the tars tarfile cannot read. Both
  reads start at the same stack depth, so a chain of extended headers
  exhausts the same recursion budget in each;
- scan_members accepts exactly the member lists expected_files() in
  fuzz/tar_rules.py, an independent reading of the rules below,
  accepts, and returns those non-directory members, in order, by
  name, leaving the list it was handed unchanged in order and
  content. A member is accepted when
  its name is a safe relative path fewer than 256 levels deep
  (MAX_DEPTH) that no earlier member has, below no earlier symlink or
  file member, and when it is a directory, a regular file, a hard link
  to an earlier regular file with the same mode, or a symlink whose
  target climbs with '..' only before its first named segment and no
  higher than the link's own depth; no file may replace a directory an
  earlier member implies;
- every symlink accepted resolves, by posixpath.normpath alone, to a
  path that is neither absolute nor above the root.

An input starting with 'R' is the tar's raw bytes. Any other input
describes members, one per line, which build_tar writes as a PAX tar,
so that libFuzzer reaches the checks past tarfile's header checksums.

Run 'python fuzz/fuzz_tar.py' from the repository root with Atheris
installed; see the README's Testing section.
"""

from __future__ import annotations

import copy
import io
import os
import sys
import tarfile
import tempfile
from typing import final

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))

from fuzz.common import ContractError, capture, check_refusal, check_silent, fuzz_argv
from fuzz.tar_rules import DEPTH_LIMIT, check_contained, expected_files
from scripts.unpack import read_members
from scripts.unpack_members import scan_members

# Record types of build_tar; any other byte is written as the type itself.
TYPES = {
    ord("d"): tarfile.DIRTYPE,
    ord("f"): tarfile.REGTYPE,
    ord("h"): tarfile.LNKTYPE,
    ord("s"): tarfile.SYMTYPE,
    ord("p"): tarfile.FIFOTYPE,
    ord("c"): tarfile.CHRTYPE,
    ord("b"): tarfile.BLKTYPE,
}
PAX = ord("x")
MODES = (0o644, 0o755, 0o600, 0o400, 0o000, 0o4755, 0o1777, 0o7777)
UNREADABLE = (tarfile.TarError, ValueError, OverflowError, RecursionError)


def build_tar(data: bytes) -> bytes:
    """Return the PAX tar that data describes.

    Each line is one record: a type byte, a mode byte (an index into
    MODES), then the name, a tab and the link target. A record of type
    'x' instead holds 'key=value', a PAX header for the next member.
    Names and PAX values are UTF-8, any invalid byte kept by
    surrogateescape; an invalid byte in a PAX keyword becomes U+FFFD.
    """
    buffer = io.BytesIO()
    pending: dict[str, str] = {}
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT) as archive:
        for record in data.split(b"\n"):
            if len(record) < 2:
                continue
            text = record[2:].decode("utf-8", "surrogateescape")
            if record[0] == PAX:
                key, _, value = text.partition("=")
                # tarfile writes a keyword as strict UTF-8, a value as bytes.
                pending[
                    key.encode("utf-8", "surrogateescape").decode("utf-8", "replace")
                ] = value
                continue
            name, _, linkname = text.partition("\t")
            info = tarfile.TarInfo(name)
            info.type = TYPES.get(record[0], record[:1])
            info.mode = MODES[record[1] % len(MODES)]
            info.linkname = linkname
            info.pax_headers = pending
            pending = {}
            archive.addfile(info)
    return buffer.getvalue()


def tar_bytes(data: bytes) -> bytes:
    """Return the tar data stands for: raw after an 'R', else built."""
    return data[1:] if data[:1] == b"R" else build_tar(data)


Member = tuple[str, bytes, str, int, int]


def describe(members: list[tarfile.TarInfo]) -> list[Member]:
    """Return what the checks read of each member, in order."""
    return [(m.name, m.type, m.linkname, m.mode, m.size) for m in members]


def read_independently(tar_path: str) -> list[Member] | None:
    """Return the members tarfile reads from the tar at tar_path, or None."""
    try:
        with tarfile.open(tar_path, "r:") as archive:
            return describe(archive.getmembers())
    except UNREADABLE:
        return None


def check_read(expected: list[Member] | None, members: object) -> None:
    """Fail unless read_members returned what tarfile reads, or refused alike."""
    if expected is None and members is not None:
        raise ContractError("read_members accepted a tar tarfile cannot read")
    if expected is not None and members is None:
        raise ContractError("read_members refused a tar tarfile reads")
    if expected is None:
        return
    if not isinstance(members, list):
        raise ContractError(f"read_members returned {type(members).__name__}")
    found = describe(members)  # pyright: ignore[reportUnknownArgumentType]
    if found != expected:
        raise ContractError(f"read_members returned {found!r}, not {expected!r}")


@final
class Handed:
    """Copies of the members handed to scan_members, and what they held.

    The order and descriptors are taken before the scan, so a scanner
    that renames, reorders or replaces what it was handed cannot also
    redefine the result the oracle expects of it.
    """

    def __init__(self, members: list[tarfile.TarInfo]) -> None:
        self.members = [copy.copy(member) for member in members]
        self.order = tuple(self.members)
        self.described = describe(self.members)

    def check_untouched(self) -> None:
        """Fail unless the list handed over still holds what it held."""
        if len(self.members) != len(self.order) or any(
            member is not original
            for member, original in zip(self.members, self.order, strict=True)
        ):
            raise ContractError("scan_members reordered the members it was handed")
        if describe(self.members) != self.described:
            raise ContractError("scan_members changed the members it was handed")


def check_scan(
    expected: list[int] | None,
    handed: Handed,
    result: dict[str, tarfile.TarInfo] | None,
) -> None:
    """Fail unless scan_members accepted and returned what the rules say."""
    handed.check_untouched()
    if expected is None and result is not None:
        raise ContractError(f"scan_members accepted {handed.described!r}")
    if expected is not None and result is None:
        raise ContractError(f"scan_members refused {handed.described!r}")
    if expected is None or result is None:
        return
    found = list(result.items())
    wanted = [(handed.described[index][0], handed.order[index]) for index in expected]
    if len(found) != len(wanted) or any(
        name != want_name or member is not want_member
        for (name, member), (want_name, want_member) in zip(found, wanted, strict=True)
    ):
        raise ContractError(f"scan_members returned {list(result)!r}")


@final
class Scratch:
    """One temporary file the tar bytes are written to."""

    def __init__(self) -> None:
        self.directory = tempfile.TemporaryDirectory(prefix="fuzz-tar-")
        self.path = os.path.join(self.directory.name, "build-artifact.tar")

    def write(self, data: bytes) -> None:
        """Replace the scratch file's contents with data."""
        with open(self.path, "wb") as handle:
            _ = handle.write(data)

    def read(self) -> list[tarfile.TarInfo]:
        """Read the scratch file's members with read_members."""
        return read_members(self.path)

    def reread(self) -> list[Member] | None:
        """Read the scratch file's members with tarfile alone."""
        return read_independently(self.path)


SCRATCH: list[Scratch] = []


def scratch() -> Scratch:
    """Return the process's scratch file, creating it on first use."""
    if not SCRATCH:
        SCRATCH.append(Scratch())
    return SCRATCH[0]


def test_one(data: bytes) -> None:
    """Check read_members and scan_members against the contract above."""
    file = scratch()
    file.write(tar_bytes(data))
    # Called the same way, so both reads have the same recursion budget.
    reference = capture(file.reread)
    read = capture(file.read)
    check_read(reference.result, read.result)
    if read.error is not None:
        check_refusal(read.output, str(read.error))
        return
    check_silent(read.output)
    assert read.result is not None
    expected = expected_files(read.result)
    handed = Handed(read.result)
    scan = capture(lambda: scan_members(handed.members))
    check_scan(expected, handed, scan.result)
    if scan.error is not None:
        check_refusal(scan.output, str(scan.error))
        return
    check_silent(scan.output)
    assert scan.result is not None
    for name, member in scan.result.items():
        if member.type == tarfile.SYMTYPE:
            check_contained(name, member.linkname)


def record(kind: str, name: str, link: str = "", mode: int = 0) -> bytes:
    """Return one build_tar record: type, mode index, name and link target."""
    text = f"{kind}{mode}{name}" + (f"\t{link}" if link else "")
    return text.encode("utf-8", "surrogateescape")


def members(*records: bytes) -> bytes:
    """Return records as one build_tar input."""
    return b"\n".join(records)


TREE = members(
    record("d", "dir", mode=1),
    record("f", "dir/file"),
    record("h", "dir/hard", "dir/file"),
    record("s", "dir/up", "../dir/file"),
    record("s", "dir/here", "./file"),
    record("s", "dir/dot", "."),
    record("f", "top", mode=1),
    record("f", "dir/sub/deep"),
)
DEEPEST = "a/" * (DEPTH_LIMIT - 1) + "a"


def raw_tar(*infos: tarfile.TarInfo) -> bytes:
    """Return 'R' and a PAX tar of infos, which build_tar cannot spell."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT) as archive:
        for info in infos:
            archive.addfile(info)
    return b"R" + buffer.getvalue()


def symlink(name: str, target: str) -> tarfile.TarInfo:
    """Return a symlink member."""
    info = tarfile.TarInfo(name)
    info.type = tarfile.SYMTYPE
    info.linkname = target
    return info


SEEDS: dict[str, bytes] = {
    "tree": TREE,
    "tree-raw": b"R" + build_tar(TREE),
    "tree-truncated": b"R" + build_tar(TREE)[:700],
    "raw-empty": b"R",
    "raw-zero-block": b"R" + b"\0" * 512,
    "deepest": members(record("f", DEEPEST)),
    "too-deep": members(record("f", DEEPEST + "/a")),
    "deepest-link": members(record("s", DEEPEST, "../" * (DEPTH_LIMIT - 1) + "x")),
    "link-climbs-to-root": members(record("s", "a/b/c", "./.././../x")),
    "link-escapes": members(record("s", "a", "../x")),
    "link-escapes-deeper": members(record("s", "a/b", "../../x")),
    "link-dotdot-after-name": members(record("s", "a/b", "x/../y")),
    "link-absolute": members(record("s", "a", "/etc/passwd")),
    "link-dotdot-prefix": members(record("s", "a", "..x/y")),
    "link-nul": members(b"x0linkpath=x\0y", record("s", "a", "x")),
    "link-empty": members(record("s", "a")),
    "below-link": members(record("s", "a", "b"), record("f", "a/x")),
    "below-file": members(record("f", "a"), record("f", "a/x")),
    "below-hardlink": members(
        record("f", "a"), record("h", "b", "a"), record("f", "b/x")
    ),
    "replaces-directory": members(record("f", "a/x"), record("f", "a")),
    "directory-after-child": members(record("f", "a/x"), record("d", "a")),
    "duplicate": members(record("f", "a"), record("f", "a")),
    "duplicate-directory": members(record("d", "a"), record("d", "a")),
    "hardlink-later": members(record("h", "a", "b"), record("f", "b")),
    "hardlink-to-directory": members(record("d", "a"), record("h", "b", "a")),
    "hardlink-to-link": members(record("s", "a", "x"), record("h", "b", "a")),
    "hardlink-to-hardlink": members(
        record("f", "a"), record("h", "b", "a"), record("h", "c", "b")
    ),
    "hardlink-mode": members(record("f", "a", mode=3), record("h", "b", "a", 4)),
    "hardlink-self": members(record("h", "a", "a")),
    "fifo": members(record("p", "a")),
    "character-device": members(record("c", "a")),
    "block-device": members(record("b", "a")),
    "unknown-type": members(record("Z", "a")),
    "contiguous-file": members(record("7", "a")),
    "name-dotdot": members(record("f", "../x")),
    "name-absolute": members(record("f", "/x")),
    "name-empty-segment": members(record("f", "a//b")),
    "name-dot": members(record("f", "./a")),
    "name-trailing-dot": members(record("f", "a/.")),
    "name-nul": members(b"x0path=a\0b", record("f", "a")),
    "name-not-utf8": members(b"f0a\xff"),
    "name-surrogate-escape": members(record("f", "\udcff")),
    "sparse-map": members(b"x0GNU.sparse.map=not-an-integer", record("f", "a")),
    "pax-mtime-inf": members(b"x0mtime=inf", record("f", "a")),
    "pax-size-negative": members(b"x0size=-1", record("f", "a"), record("f", "b")),
    "pax-keyword-not-utf8": members(b"x0\xe6\xe6=1", b"x0path=\xe6", record("f", "a")),
    "pax-path-override": members(b"x0path=../x", record("f", "a")),
    "pax-global-chain": members(*[b"g0a"] * 329, record("f", "a")),
    "pax-global-chain-long": members(*[b"g0a"] * 2000, record("f", "a")),
    "message-escapes": raw_tar(symlink("x\n::error::y%0A\r", "/abs")),
}


def main() -> None:
    """Fuzz test_one under Atheris, from the seeds unless given inputs."""
    # Atheris is no dependency: the central fuzz job brings its own.
    # aislop-ignore-next-line ai-slop/hallucinated-import
    import atheris  # pyright: ignore[reportMissingModuleSource]

    atheris.instrument_all()  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
    _ = atheris.Setup(fuzz_argv(sys.argv, SEEDS), test_one)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
