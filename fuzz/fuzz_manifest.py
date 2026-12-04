# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Fuzz scripts.manifest.load, which parses the manifest unpack trusts.

The manifest is untrusted input (scripts/unpack.py: "The artefact is
untrusted input: the producer job ran the project's code"). load() is
documented to "Parse and validate the manifest at path", and validate()
to "Return value as a Manifest, or fail naming the first problem",
where fail() prints "message as one '::error::' line and raise[s]
ManifestError".

The contract checked here, for any bytes:

- load() raises nothing but ManifestError, and a refusal prints the
  one escaped '::error::' line fail() documents;
- it accepts exactly the documents parse(), an independent reading of
  the schema in scripts/manifest_schema.py, finds no problem in, and
  returns the parsed document whole;
- the canonical bytes of an accepted manifest load back to an equal
  manifest, and are a fixed point of canonical().

Run 'python fuzz/fuzz_manifest.py' from the repository root with
Atheris installed; see the README's Testing section.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from collections.abc import Callable
from typing import cast

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))

from fuzz.common import ContractError, capture, check_refusal, check_silent, fuzz_argv
from scripts.manifest import Manifest, canonical, load

MANIFEST_KEYS = frozenset(
    (
        "schema",
        "action",
        "artifact_name",
        "root",
        "created_at",
        "run_id",
        "run_attempt",
        "repository",
        "sha",
        "tar",
        "files",
    )
)
STRING_KEYS = MANIFEST_KEYS - {"schema", "tar", "files"}
TAR_KEYS = frozenset(("path", "sha256", "size"))
REGULAR_KEYS = frozenset(("path", "sha256", "size", "mode"))
SYMLINK_KEYS = frozenset(("path", "symlink"))
HEX = frozenset("0123456789abcdef")
OCTAL = frozenset("01234567")
DIGITS = frozenset("0123456789")
# 2026-01-31T12:00:00Z: a digit at every index not named here.
TIMESTAMP_PUNCTUATION = {4: "-", 7: "-", 10: "T", 13: ":", 16: ":", 19: "Z"}


def encodable(text: str) -> bool:
    """Return whether text holds no lone surrogate, so UTF-8 can carry it."""
    return not any(0xD800 <= ord(char) <= 0xDFFF for char in text)


def safe_path(value: object) -> bool:
    """Return whether value is a non-empty, relative, normalised POSIX path.

    manifest_schema.path_problem: not empty, valid UTF-8, not absolute,
    no NUL, no '..' segment, and no '.' or empty segment.
    """
    if not isinstance(value, str) or not value or not encodable(value):
        return False
    if value[0] == "/" or "\0" in value:
        return False
    return all(segment not in ("", ".", "..") for segment in value.split("/"))


def is_count(value: object) -> bool:
    """Return whether value is a JSON integer of at least 0; true is not one."""
    return type(value) is int and value >= 0


def is_digest(value: object) -> bool:
    """Return whether value is 64 lower-case hex digits."""
    return isinstance(value, str) and len(value) == 64 and set(value) <= HEX


def is_timestamp(value: str) -> bool:
    """Return whether value is spelled like 2026-01-31T12:00:00Z, ASCII digits only."""
    if len(value) != 20:
        return False
    return all(
        char == TIMESTAMP_PUNCTUATION[index]
        if index in TIMESTAMP_PUNCTUATION
        else char in DIGITS
        for index, char in enumerate(value)
    )


def as_object(value: object, keys: frozenset[str]) -> dict[str, object] | None:
    """Return value as a JSON object holding exactly keys, or None."""
    if not isinstance(value, dict):
        return None
    obj = cast("dict[str, object]", value)
    return obj if obj.keys() == keys else None


def entry_problem(entry: object) -> str | None:
    """Return why entry is not a valid files[] entry, or None."""
    symlink = as_object(entry, SYMLINK_KEYS)
    regular = as_object(entry, REGULAR_KEYS)
    if symlink is not None:
        target = symlink["symlink"]
        if not isinstance(target, str) or not target or not encodable(target):
            return "symlink target"
        path = symlink["path"]
    elif regular is not None:
        if not is_digest(regular["sha256"]) or not is_count(regular["size"]):
            return "regular entry digest"
        mode = regular["mode"]
        if not isinstance(mode, str) or len(mode) != 4 or not set(mode) <= OCTAL:
            return "regular entry mode"
        path = regular["path"]
    else:
        return "entry keys"
    return None if safe_path(path) else "entry path"


Trie = dict[str, "Trie"]


def files_problem(files: object) -> str | None:
    """Return why files is not a sorted list of entries none lies below, or None.

    Ancestors are found with a trie of segments, so the check stays
    linear in the size of the input. Paths are safe by then, so no
    segment is empty, and the empty key marks a listed path.
    """
    if not isinstance(files, list):
        return "files is not a list"
    paths: list[str] = []
    for entry in cast("list[object]", files):
        problem = entry_problem(entry)
        if problem is not None:
            return problem
        paths.append(cast("str", cast("dict[str, object]", entry)["path"]))
    if any(earlier >= later for earlier, later in zip(paths, paths[1:], strict=False)):
        return "files not strictly sorted"
    trie: Trie = {}
    for path in paths:
        node = trie
        for segment in path.split("/"):
            if "" in node:
                return "path lies below a listed path"
            node = node.setdefault(segment, {})
        node[""] = {}
    return None


def value_problem(value: object) -> str | None:
    """Return why the parsed document is not a manifest, or None."""
    obj = as_object(value, MANIFEST_KEYS)
    if obj is None:
        return "manifest keys"
    schema = obj["schema"]
    if type(schema) is not int or schema != 1:
        return "schema"
    for key in STRING_KEYS:
        text = obj[key]
        if not isinstance(text, str) or not encodable(text):
            return f"{key} is not a UTF-8 string"
    if not safe_path(obj["root"]):
        return "root"
    if not is_timestamp(cast("str", obj["created_at"])):
        return "created_at"
    tar = as_object(obj["tar"], TAR_KEYS)
    if tar is None:
        return "tar keys"
    tar_path = tar["path"]
    if not safe_path(tar_path) or "/" in cast("str", tar_path):
        return "tar.path"
    if not is_digest(tar["sha256"]) or not is_count(tar["size"]):
        return "tar digest"
    return files_problem(obj["files"])


def parse(data: bytes) -> tuple[object, str | None]:
    """Return the JSON document in data and why it is no manifest, or None.

    Strict JSON: UTF-8, no duplicate key, and no NaN or Infinity.
    """
    flaws: list[str] = []

    def pairs(items: list[tuple[str, object]]) -> dict[str, object]:
        if len({key for key, _ in items}) != len(items):
            flaws.append("duplicate key")
        return dict(items)

    def constant(name: str) -> None:
        flaws.append(f"constant {name}")

    try:
        value: object = json.loads(  # pyright: ignore[reportAny]
            data.decode("utf-8"), object_pairs_hook=pairs, parse_constant=constant
        )
    except (UnicodeDecodeError, ValueError, RecursionError) as error:
        return None, f"not JSON: {type(error).__name__}"
    if flaws:
        return value, flaws[0]
    return value, value_problem(value)


def same(left: object, right: object) -> bool:
    """Return whether left and right are equal JSON values of equal types.

    Plain '==' would pass true for 1 and 1.0 for 1.
    """
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        mine = cast("dict[str, object]", left)
        theirs = cast("dict[str, object]", right)
        return mine.keys() == theirs.keys() and all(
            same(item, theirs[key]) for key, item in mine.items()
        )
    if isinstance(left, list):
        mine_list = cast("list[object]", left)
        theirs_list = cast("list[object]", right)
        return len(mine_list) == len(theirs_list) and all(
            map(same, mine_list, theirs_list)
        )
    return left == right


def check_verdict(problem: str | None, accepted: object) -> None:
    """Fail unless load accepted the document exactly when it has no problem."""
    if problem is None and accepted is None:
        raise ContractError("load refused a valid manifest")
    if problem is not None and accepted is not None:
        raise ContractError(f"load accepted a manifest with a problem: {problem}")


def check_value(expected: object, manifest: object) -> None:
    """Fail unless load returned the document as parsed, whole."""
    if not same(expected, manifest):
        raise ContractError(f"load returned {manifest!r}, not {expected!r}")


def check_round_trip(manifest: Manifest, reload: Callable[[bytes], Manifest]) -> None:
    """Fail unless the canonical bytes reload equal and are a fixed point."""
    data = canonical(manifest)
    reloaded = reload(data)
    if not same(reloaded, manifest):
        raise ContractError(f"canonical bytes reload as {reloaded!r}")
    if canonical(reloaded) != data:
        raise ContractError("canonical() is not a fixed point")


class Scratch:
    """One temporary file the manifest bytes are written to."""

    directory: tempfile.TemporaryDirectory[str]
    path: str

    def __init__(self) -> None:
        self.directory = tempfile.TemporaryDirectory(prefix="fuzz-manifest-")
        self.path = os.path.join(self.directory.name, "build-artifact.manifest.json")

    def load(self, data: bytes) -> Manifest:
        """Write data to the scratch file and load it."""
        with open(self.path, "wb") as handle:
            _ = handle.write(data)
        return load(self.path)


SCRATCH: list[Scratch] = []


def scratch() -> Scratch:
    """Return the process's scratch file, creating it on first use."""
    if not SCRATCH:
        SCRATCH.append(Scratch())
    return SCRATCH[0]


def reload_strictly(data: bytes) -> Manifest:
    """Load data, failing on a refusal or on any output."""
    outcome = capture(lambda: scratch().load(data))
    if outcome.result is None:
        raise ContractError(f"canonical bytes refused: {outcome.error}")
    check_silent(outcome.output)
    return outcome.result


def test_one(data: bytes) -> None:
    """Check load against the contract above for one input."""
    outcome = capture(lambda: scratch().load(data))
    expected, problem = parse(data)
    check_verdict(problem, outcome.result)
    if outcome.error is not None:
        check_refusal(outcome.output, str(outcome.error))
        return
    check_silent(outcome.output)
    assert outcome.result is not None
    check_value(expected, outcome.result)
    check_round_trip(outcome.result, reload_strictly)


VALID: dict[str, object] = {
    "schema": 1,
    "action": "lfreleng-actions/build-artifact-action",
    "artifact_name": "maven-m2repo",
    "root": "m2repo",
    "created_at": "2026-11-04T12:00:00Z",
    "run_id": "41830119310",
    "run_attempt": "1",
    "repository": "onap/cps",
    "sha": "32250c531" + "0" * 31,
    "tar": {"path": "build-artifact.tar", "sha256": "ab" * 32, "size": 1000},
    "files": [
        {"path": "bin/run.sh", "sha256": "0" * 64, "size": 20, "mode": "0755"},
        {"path": "link", "symlink": "bin/run.sh"},
        {"path": "org/pkg/a.pom", "sha256": "f" * 64, "size": 11, "mode": "0644"},
    ],
}


def seed(ascii_only: bool = False, **changes: object) -> bytes:
    """Return VALID with changes, as JSON bytes.

    A lone surrogate cannot be written as UTF-8, so a document holding
    one is written with ASCII escapes.
    """
    document = {**VALID, **changes}
    text = json.dumps(document, ensure_ascii=ascii_only)
    if not encodable(text):
        text = json.dumps(document)
    return text.encode("utf-8")


def regular(path: str, mode: str = "0644") -> dict[str, object]:
    """Return a files[] entry for a regular file at path."""
    return {"path": path, "sha256": "1" * 64, "size": 0, "mode": mode}


def tar_entry(**changes: object) -> dict[str, object]:
    """Return VALID's tar entry with changes."""
    return {**cast("dict[str, object]", VALID["tar"]), **changes}


SEEDS: dict[str, bytes] = {
    "valid": seed(),
    "valid-canonical": json.dumps(VALID, sort_keys=True, indent=2).encode() + b"\n",
    "valid-no-files": seed(files=[]),
    "valid-unicode": seed(
        artifact_name="名前 %0A",
        root="café",
        files=[
            regular("a\nb%25"),
            regular("cafe\u0301/na\u00efve\u2028.txt", "7777"),
            {"path": "z", "symlink": "../../\u200d/x"},
        ],
    ),
    "valid-escaped": seed(
        ascii_only=True, root="\u00e9t\u00e9", artifact_name="\u2603"
    ),
    "valid-siblings": seed(files=[regular("a"), regular("a-b"), regular("a.b/c")]),
    "valid-largest-int": seed(tar=tar_entry(size=int("9" * 4300))),
    "valid-deep-path": seed(files=[regular("a/" * 5000 + "a")]),
    "bom": b"\xef\xbb\xbf" + seed(),
    "duplicate-key": seed().replace(b'{"schema": 1', b'{"schema": 1, "schema": 1', 1),
    "nan-size": seed().replace(b'"size": 1000', b'"size": NaN', 1),
    "infinity-size": seed().replace(b'"size": 1000', b'"size": -Infinity', 1),
    "too-large-int": seed().replace(b'"size": 1000', b'"size": 1' + b"0" * 4300, 1),
    "float-size": seed(tar=tar_entry(size=1000.0)),
    "bool-size": seed(tar=tar_entry(size=True)),
    "bool-schema": seed(schema=True),
    "schema-2": seed(schema=2),
    "negative-size": seed(tar=tar_entry(size=-1)),
    "upper-case-sha": seed(tar=tar_entry(sha256="AB" * 32)),
    "short-sha": seed(tar=tar_entry(sha256="ab" * 31)),
    "tar-in-directory": seed(tar=tar_entry(path="dist/build-artifact.tar")),
    "tar-dotdot": seed(tar=tar_entry(path="..")),
    "fullwidth-timestamp": seed(created_at="\uff12\uff10\uff12\uff16-11-04T12:00:00Z"),
    "timestamp-offset": seed(created_at="2026-11-04T12:00:00+00:00"),
    "unsorted": seed(files=[regular("b"), regular("a")]),
    "repeated-path": seed(files=[regular("a"), regular("a")]),
    "below-listed": seed(
        files=[{"path": "link", "symlink": "/etc"}, regular("link/passwd")]
    ),
    "below-past-sibling": seed(files=[regular("a"), regular("a-b"), regular("a/b")]),
    "mode-short": seed(files=[regular("a", "755")]),
    "mode-eight": seed(files=[regular("a", "0800")]),
    "mode-fullwidth": seed(files=[regular("a", "\uff10644")]),
    "symlink-and-digest": seed(
        files=[{"path": "a", "symlink": "b", "sha256": "1" * 64}]
    ),
    "symlink-empty": seed(files=[{"path": "a", "symlink": ""}]),
    "symlink-surrogate": seed(files=[{"path": "a", "symlink": "\udc80"}]),
    "path-surrogate": seed(files=[regular("\ud800")]),
    "path-nul": seed(files=[regular("a\0b")]),
    "path-dot": seed(files=[regular("a/./b")]),
    "path-trailing-slash": seed(files=[regular("a/")]),
    "path-absolute": seed(files=[regular("/etc/passwd")]),
    "root-escape-message": seed(root="../x\ny%\r"),
    "root-surrogate": seed(root="\udcff"),
    "string-surrogate": seed(sha="\ud83d"),
    "run-id-number": seed(run_id=41830119310),
    "extra-key": seed(extra="x"),
    "surrogate-key": seed(ascii_only=True, **{"\ud800": 1}),
    "files-object": seed(files={}),
    "not-json": b"{",
    "not-utf8": b"\xff",
    "empty": b"",
    "deep-nesting": b"[" * 20_000 + b"]" * 20_000,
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
