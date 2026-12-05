# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""An independent reading of the rules 'unpack' holds tar members to.

fuzz/fuzz_tar.py checks scan_members against expected_files, and every
symlink scan_members accepts against check_contained. Both restate the
documented rules rather than call the code under test.
"""

from __future__ import annotations

import posixpath
import tarfile

from fuzz.common import ContractError

REGULAR = frozenset(
    (tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.CONTTYPE, tarfile.GNUTYPE_SPARSE)
)
# scripts/unpack_members.py: a member "nested deeper than 256 levels".
DEPTH_LIMIT = 256


def ancestors(name: str) -> list[str]:
    """Return every proper ancestor of name, shortest first."""
    return [name[:index] for index, char in enumerate(name) if char == "/"]


def safe_name(name: str) -> bool:
    """Return whether name is a non-empty, relative, normalised path.

    manifest_schema.path_problem: not empty, valid UTF-8, not absolute,
    no NUL, no '..' segment, and no '.' or empty segment.
    """
    if not name or name[0] == "/" or "\0" in name:
        return False
    if any(0xD800 <= ord(char) <= 0xDFFF for char in name):
        return False
    return all(segment not in ("", ".", "..") for segment in name.split("/"))


def link_stays_inside(name: str, target: str) -> bool:
    """Return whether a symlink at name to target stays inside, by the rule.

    Walks the target from the link's directory: '.' and empty segments
    stay put, '..' climbs one directory and is allowed only while no
    named segment has been seen and the walk is below the root.
    """
    if not target or "\0" in target or target[0] == "/":
        return False
    depth = name.count("/")
    named = False
    for segment in target.split("/"):
        if segment in ("", "."):
            continue
        if segment != "..":
            named = True
        elif named or depth == 0:
            return False
        else:
            depth -= 1
    return True


def member_kind(
    member: tarfile.TarInfo, kinds: dict[str, str], modes: dict[str, int]
) -> str | None:
    """Return the kind of member, or None when unpack must refuse its type."""
    if member.type == tarfile.DIRTYPE:
        return "dir"
    if member.type in REGULAR:
        return "file"
    if member.type == tarfile.LNKTYPE:
        target = member.linkname
        if kinds.get(target) != "file" or modes[target] != member.mode & 0o7777:
            return None
        return "hardlink"
    if member.type == tarfile.SYMTYPE:
        return "symlink" if link_stays_inside(member.name, member.linkname) else None
    return None


def expected_files(members: list[tarfile.TarInfo]) -> list[int] | None:
    """Return the indices of the non-directory members unpack accepts, or None."""
    kinds: dict[str, str] = {}
    modes: dict[str, int] = {}
    implied: set[str] = set()
    accepted: list[int] = []
    for index, member in enumerate(members):
        name = member.name
        if not safe_name(name) or name.count("/") >= DEPTH_LIMIT or name in kinds:
            return None
        parents = ancestors(name)
        if any(kinds.get(parent, "dir") != "dir" for parent in parents):
            return None
        kind = member_kind(member, kinds, modes)
        if kind is None:
            return None
        if kind != "dir":
            if name in implied:
                return None
            accepted.append(index)
        kinds[name] = kind
        modes[name] = member.mode & 0o7777
        implied.update(parents)
    return accepted


def check_contained(name: str, target: str) -> None:
    """Fail unless the symlink name -> target resolves lexically inside the root."""
    resolved = posixpath.normpath(posixpath.join(posixpath.dirname(name), target))
    if resolved.startswith("/") or resolved == ".." or resolved.startswith("../"):
        raise ContractError(f"symlink {name!r} -> {target!r} resolves to {resolved!r}")
