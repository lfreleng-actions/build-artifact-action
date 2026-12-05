# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Fuzz the equivalent-name keys of the overlay in 'unpack' mode.

scripts/unpack_names.py: "A case-insensitive or normalising filesystem
treats 'Jump' and 'jump', or the NFC and NFD forms of 'café', as
one name; case-insensitive HFS+ also ignores code points such as U+200D
ZERO WIDTH JOINER." name_key is to "Return the key under which
equivalent spellings of segment collide": "Ignorable code points are
dropped, then the NFC form is case folded". path_key is to "Return the
key of each segment of path, in order". ArtefactNames.add fails on a
second spelling of one key, so a key that splits two such spellings
lets both through.

The contract checked here, for any text, valid UTF-8 or not:

- name_key is idempotent: the key of a key is that key;
- the NFC form, the NFD form and the folded form of a segment have
  the segment's own key. The README defines two segments as aliases
  "when their Unicode NFC forms match after case folding, ignoring
  Unicode's default ignorable code points", so the folded form is the
  case folded NFC form of the segment with those code points dropped.
  Folding the text as given, or its NFD form, is no alias by that
  rule: folding U+0345 before a mark it follows gives a different
  string from folding its canonically equal reordering, and an
  ignorable between them blocks that reordering;
- inserting any code point of IGNORABLE_RANGES anywhere in a segment
  leaves its key unchanged, and no key holds one of those code points;
- path_key of segments joined by '/' is the tuple of their keys, in
  order, one per segment.

The first byte of an input picks a range of IGNORABLE_RANGES, the next
two an offset within it, and the fourth where in the segment to insert
that code point; the rest is the text, decoded as UTF-8 with any
invalid byte kept as a lone surrogate.

Run 'python fuzz/fuzz_names.py' from the repository root with Atheris
installed; see the README's Testing section.
"""

from __future__ import annotations

import os
import sys
import unicodedata
from collections.abc import Callable

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))

from fuzz.common import ContractError, fuzz_argv
from scripts.unpack_names import IGNORABLE_RANGES, name_key, path_key

KeyFunction = Callable[[str], str]
PathKeyFunction = Callable[[str], tuple[str, ...]]


def ignorable(point: int) -> bool:
    """Return whether point lies in one of the documented IGNORABLE_RANGES."""
    return any(first <= point <= last for first, last in IGNORABLE_RANGES)


def without_ignorables(text: str) -> str:
    """Return text with every code point of IGNORABLE_RANGES dropped."""
    return "".join(char for char in text if not ignorable(ord(char)))


def planted(data: bytes) -> tuple[str, int]:
    """Return the ignorable code point and insert position data picks."""
    first, last = IGNORABLE_RANGES[data[0] % len(IGNORABLE_RANGES)]
    offset = int.from_bytes(data[1:3], "big") % (last - first + 1)
    return chr(first + offset), data[3]


def check_idempotent(key: KeyFunction, segment: str) -> None:
    """Fail unless the key of segment's key is that key."""
    once = key(segment)
    twice = key(once)
    if twice != once:
        raise ContractError(f"key of {segment!r} is {once!r}, whose key is {twice!r}")


def check_equivalents(key: KeyFunction, segment: str) -> None:
    """Fail unless segment's NFC, NFD and folded forms share its key."""
    expected = key(segment)
    for form in (
        unicodedata.normalize("NFC", segment),
        unicodedata.normalize("NFD", segment),
        unicodedata.normalize("NFC", without_ignorables(segment)).casefold(),
    ):
        found = key(form)
        if found != expected:
            raise ContractError(
                f"key of {form!r} is {found!r}, of {segment!r} {expected!r}"
            )


def check_ignorable(key: KeyFunction, segment: str, point: str, at: int) -> None:
    """Fail unless point, inserted at any place, leaves segment's key alone."""
    expected = key(segment)
    position = at % (len(segment) + 1)
    spelled = segment[:position] + point + segment[position:]
    found = key(spelled)
    if found != expected:
        raise ContractError(f"key of {spelled!r} is {found!r}, not {expected!r}")
    held = [char for char in found if ignorable(ord(char))]
    if held:
        raise ContractError(f"key {found!r} of {segment!r} holds ignorable {held!r}")


def check_path_key(
    keys: PathKeyFunction, key: KeyFunction, segments: list[str]
) -> None:
    """Fail unless the key of the joined path is each segment's key, in order."""
    expected = tuple(key(segment) for segment in segments)
    found = keys("/".join(segments))
    if found != expected:
        raise ContractError(f"path key of {segments!r} is {found!r}, not {expected!r}")


def test_one(data: bytes) -> None:
    """Check name_key and path_key against the contract above."""
    if len(data) < 4:
        return
    point, at = planted(data)
    text = data[4:].decode("utf-8", "surrogateescape")
    segments = text.split("/")
    for segment in segments:
        check_idempotent(name_key, segment)
        check_equivalents(name_key, segment)
        check_ignorable(name_key, segment, point, at)
    check_path_key(path_key, name_key, segments)


def seed(text: str, choice: int = 0, offset: int = 0, at: int = 0) -> bytes:
    """Return the input that plants range choice, offset and position in text."""
    head = bytes((choice,)) + offset.to_bytes(2, "big") + bytes((at,))
    return head + text.encode("utf-8", "surrogateescape")


SEEDS: dict[str, bytes] = {
    "too-short": b"\0\0\0",
    "empty": seed(""),
    "ascii": seed("Jump", 6, 0, 2),
    "case": seed("JUMP/jump/JuMp", 6, 2, 1),
    "nfc": seed("\u00e9t\u00e9", 0, 0, 4),
    "nfd": seed("e\u0301te\u0301", 1, 0, 4),
    "combining-order": seed("a\u0323\u0302/a\u0302\u0323", 2),
    "sharp-s": seed("Stra\u00dfe/STRASSE/\u1e9e", 3),
    "final-sigma": seed("\u039f\u03a3/\u03bf\u03c2/\u03bf\u03c3", 4),
    "dotted-i": seed("\u0130/i\u0307/\u0131", 5),
    "angstrom": seed("\u212b/\u00c5/A\u030a", 7),
    "ligature": seed("\ufb01le/\ufb03", 8),
    "iota-subscript": seed("\u1f80/\u1f88/\u1fb3/\u1fbc", 9),
    "hangul": seed("\ud55c\uae00/\u1112\u1161\u11ab", 10),
    "hangul-filler": seed("\u1100\u115f\u1160", 3, 1, 1),
    "zero-width-joiner": seed("a\u200db", 6, 4, 0),
    "variation-selector": seed("\u2603\ufe0f", 11, 15, 1),
    "tag-characters": seed("x\U000e0041", 16, 4095, 2),
    "musical-symbols": seed("\U0001d15e/\U0001d157\U0001d165", 15, 7, 1),
    "combining-grapheme-joiner": seed("a\u034f\u0301", 1, 0, 1),
    "ypogegrammeni-joiner-mark": seed("\u0345\u034f\u0301/\u0345\u200d\u0301"),
    "ypogegrammeni-composed-mark": seed("\u1fbc\u0323/\u1f80\u0308\ufe0f"),
    "bom": seed("\ufeffname", 11, 0, 0),
    "dots": seed("./../...", 12),
    "slashes": seed("///", 13),
    "not-utf8": b"\x10\x00\x00\x05a\xff\xfe/\xc3",
    "surrogate-escapes": seed("\udcff\udc80", 14),
    "all-ranges-wrap": seed("z", 255, 65535, 255),
    "ypogegrammeni-before-mark": seed("\u0345\u0301\u200d\u1e9e", 6),
    "long": seed("\u00c5\u0301\u200d\u1e9e/" * 1000, 6, 1, 200),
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
