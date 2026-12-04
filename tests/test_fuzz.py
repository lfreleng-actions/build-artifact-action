# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Replay the fuzz harnesses' seeds and prove each oracle can fail.

Runs without Atheris: the harnesses import it only to start fuzzing.
"""

from __future__ import annotations

import io
import os
import shutil
import subprocess
import tarfile
import tempfile
import unicodedata
import unittest
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import cast

from fuzz import fuzz_manifest, fuzz_names, fuzz_tar, tar_rules
from fuzz.common import (
    ContractError,
    capture,
    check_refusal,
    check_silent,
    fuzz_argv,
    unescape,
)
from scripts.manifest import Manifest, canonical
from scripts.manifest_schema import fail
from scripts.unpack_names import name_key, path_key

ROOT = Path(__file__).resolve().parent.parent
HARNESSES: Mapping[str, tuple[Mapping[str, bytes], Callable[[bytes], None]]] = {
    "fuzz_manifest": (fuzz_manifest.SEEDS, fuzz_manifest.test_one),
    "fuzz_tar": (fuzz_tar.SEEDS, fuzz_tar.test_one),
    "fuzz_names": (fuzz_names.SEEDS, fuzz_names.test_one),
}
# Built from parts, so that this file does not match the discovery rule.
NEEDLE = "import " + "atheris"


class SeedTest(unittest.TestCase):
    """Every seed holds the contract its harness checks."""

    def test_seeds_hold(self) -> None:
        for harness, (seeds, test_one) in HARNESSES.items():
            for name, data in seeds.items():
                with self.subTest(harness=harness, seed=name):
                    test_one(data)

    def test_nesting_seed_reaches_the_recursion_limit(self) -> None:
        self.assertGreaterEqual(len(fuzz_manifest.SEEDS["deep-nesting"]), 40000)

    def test_depth_seeds_straddle_the_limit(self) -> None:
        for name, slashes in (("deepest", 255), ("too-deep", 256)):
            with self.subTest(seed=name):
                data = fuzz_tar.tar_bytes(fuzz_tar.SEEDS[name])
                with tarfile.open(fileobj=io.BytesIO(data)) as archive:
                    self.assertEqual(archive.getmembers()[0].name.count("/"), slashes)


class DiscoveryTest(unittest.TestCase):
    """The harness discovery text appears in harness files and nowhere else."""

    def test_only_harnesses_hold_the_needle(self) -> None:
        git = shutil.which("git")
        if git is None or not (ROOT / ".git").exists():
            self.skipTest("needs a git checkout to list tracked files")
        listed = subprocess.run(
            [git, "ls-files", "-z", "--", "*.py"],
            cwd=ROOT,
            capture_output=True,
            check=True,
        ).stdout.decode("utf-8")
        holders = sorted(
            name
            for name in listed.split("\0")
            if name and NEEDLE in (ROOT / name).read_text(encoding="utf-8")
        )
        tracked = [name for name in holders if name.startswith("fuzz/fuzz_")]
        self.assertEqual(holders, tracked)

    def test_each_harness_imports_inside_main(self) -> None:
        for harness in HARNESSES:
            with self.subTest(harness=harness):
                text = (ROOT / "fuzz" / f"{harness}.py").read_text(encoding="utf-8")
                lines = [line for line in text.splitlines() if NEEDLE in line]
                self.assertEqual(
                    [line.strip()[: len(NEEDLE)] for line in lines], [NEEDLE]
                )
                self.assertTrue(lines[0].startswith("    "))
                main = text.index("def main() -> None:")
                self.assertGreater(text.index(lines[0]), main)


class FuzzArgvTest(unittest.TestCase):
    """fuzz_argv appends the seeds unless an argument names a file."""

    def scratch(self) -> str:
        """Return a new directory removed after the test."""
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory)
        return directory

    def test_appends_seed_directory(self) -> None:
        argv = ["harness.py", "-runs=0", self.scratch()]
        result = fuzz_argv(argv, {"one": b"1", "two": b"22"})
        self.addCleanup(shutil.rmtree, result[-1])
        self.assertEqual(result[:-1], argv)
        seeds = Path(result[-1])
        self.assertEqual(
            sorted((path.name, path.read_bytes()) for path in seeds.iterdir()),
            [("one", b"1"), ("two", b"22")],
        )

    def test_file_argument_runs_alone(self) -> None:
        path = os.path.join(self.scratch(), "input")
        _ = Path(path).write_bytes(b"x")
        argv = ["harness.py", path]
        self.assertEqual(fuzz_argv(argv, {"one": b"1"}), argv)


class CommonOracleTest(unittest.TestCase):
    """The shared checks reject output fail() would not print."""

    def test_capture_is_strict_utf8(self) -> None:
        with self.assertRaises(UnicodeEncodeError):
            _ = capture(lambda: print("\udcff"))

    def test_capture_lets_other_errors_escape(self) -> None:
        def broken() -> None:
            raise ValueError("boom")

        with self.assertRaises(ValueError):
            _ = capture(broken)

    def test_refusal_accepts_fail(self) -> None:
        outcome = capture(lambda: fail("a\nb%c\udcff"))
        self.assertIsNotNone(outcome.error)
        check_refusal(outcome.output, str(outcome.error))

    def test_refusal_rejects_wrong_output(self) -> None:
        for output, message in (
            ("", "m"),
            ("::error::m", "m"),
            ("::warning::m\n", "m"),
            ("::error::a\n::error::b\n", "a\nb"),
            ("::error::a\rb\n", "a\rb"),
            ("::error::other\n", "m"),
            ("::error::100%\n", "100%"),
            ("::error::\udcff\n", "\udcff"),
        ):
            with self.subTest(output=output), self.assertRaises(ContractError):
                check_refusal(output, message)

    def test_unescape_rejects_stray_percent(self) -> None:
        self.assertEqual(unescape("%25%0D%0A"), "%\r\n")
        with self.assertRaises(ContractError):
            _ = unescape("%41")

    def test_silent_rejects_output(self) -> None:
        check_silent("")
        with self.assertRaises(ContractError):
            check_silent("::error::m\n")


class ManifestOracleTest(unittest.TestCase):
    """The manifest oracles reject a wrong verdict or a wrong value."""

    def valid(self) -> Manifest:
        data = fuzz_manifest.seed()
        value, problem = fuzz_manifest.parse(data)
        self.assertIsNone(problem)
        return cast("Manifest", value)

    def test_parse_finds_problems(self) -> None:
        for data in (
            fuzz_manifest.seed(schema=True),
            fuzz_manifest.seed(files=[fuzz_manifest.regular("a", mode="0x44")]),
            fuzz_manifest.seed(
                files=[fuzz_manifest.regular("b"), fuzz_manifest.regular("a")]
            ),
            fuzz_manifest.seed(
                files=[fuzz_manifest.regular("a"), fuzz_manifest.regular("a/b")]
            ),
            b'{"schema": 1, "schema": 1}',
            b"NaN",
            b"\xff",
        ):
            with self.subTest(data=data[:60]):
                self.assertIsNotNone(fuzz_manifest.parse(data)[1])

    def test_verdict_rejects_disagreement(self) -> None:
        fuzz_manifest.check_verdict(None, self.valid())
        fuzz_manifest.check_verdict("problem", None)
        with self.assertRaises(ContractError):
            fuzz_manifest.check_verdict(None, None)
        with self.assertRaises(ContractError):
            fuzz_manifest.check_verdict("problem", self.valid())

    def test_value_rejects_changed_document(self) -> None:
        fuzz_manifest.check_value({"a": [1, "x"]}, {"a": [1, "x"]})
        for wrong in (
            {"a": [1.0, "x"]},
            {"a": [True, "x"]},
            {"a": ["x", 1]},
            {"a": [1]},
        ):
            with self.subTest(wrong=wrong), self.assertRaises(ContractError):
                fuzz_manifest.check_value({"a": [1, "x"]}, wrong)

    def test_round_trip_rejects_changed_reload(self) -> None:
        manifest = self.valid()
        fuzz_manifest.check_round_trip(manifest, fuzz_manifest.reload_strictly)

        def shifted(data: bytes) -> Manifest:
            reloaded = fuzz_manifest.reload_strictly(data)
            return cast(
                "Manifest", cast(object, {**reloaded, "root": reloaded["root"] + "x"})
            )

        with self.assertRaises(ContractError):
            fuzz_manifest.check_round_trip(manifest, shifted)
        self.assertNotEqual(canonical(manifest), b"")


class TarOracleTest(unittest.TestCase):
    """The tar oracles reject a wrong read, verdict or result."""

    def members(self, key: str) -> list[tarfile.TarInfo]:
        data = fuzz_tar.tar_bytes(fuzz_tar.SEEDS[key])
        with tarfile.open(fileobj=io.BytesIO(data)) as archive:
            return archive.getmembers()

    def test_read_rejects_disagreement(self) -> None:
        members = self.members("tree")
        described = fuzz_tar.describe(members)
        fuzz_tar.check_read(described, members)
        fuzz_tar.check_read(None, None)
        wrong: list[tuple[list[fuzz_tar.Member] | None, object]] = [
            (None, members),
            (described, None),
            (described, members[1:]),
            (described, members[::-1]),
            (described, tuple(members)),
            (described, tuple(reversed(members))),
        ]
        for index, (expected, found) in enumerate(wrong):
            with self.subTest(case=index), self.assertRaises(ContractError):
                fuzz_tar.check_read(expected, found)

    def test_scan_rejects_disagreement(self) -> None:
        members = self.members("tree")
        expected = tar_rules.expected_files(members)
        self.assertIsNotNone(expected)
        assert expected is not None
        handed = fuzz_tar.Handed(members)
        given = handed.members
        right = {given[index].name: given[index] for index in expected}
        fuzz_tar.check_scan(expected, handed, right)
        fuzz_tar.check_scan(None, handed, None)
        names = list(right)
        wrong: list[tuple[list[int] | None, dict[str, tarfile.TarInfo] | None]] = [
            (None, right),
            (expected, None),
            (expected, {name: right[name] for name in names[1:]}),
            (expected, {name: right[name] for name in reversed(names)}),
            (expected, {**right, "dir": given[0]}),
            (expected, dict.fromkeys(names, given[0])),
        ]
        for wanted, result in wrong:
            with self.subTest(result=result), self.assertRaises(ContractError):
                fuzz_tar.check_scan(wanted, handed, result)

    def test_scan_rejects_mutated_input(self) -> None:
        members = self.members("tree")
        expected = tar_rules.expected_files(members)
        assert expected is not None

        def rename(given: list[tarfile.TarInfo]) -> None:
            self.assertTrue(given[1].isreg())
            given[1].name = "../escape"

        def reverse(given: list[tarfile.TarInfo]) -> None:
            given.reverse()

        for mutate in (rename, reverse):
            handed = fuzz_tar.Handed(members)
            mutate(handed.members)
            # What an oracle reading the mutated list would expect.
            given = handed.members
            result = {given[index].name: given[index] for index in expected}
            with self.subTest(mutate=mutate.__name__), self.assertRaises(ContractError):
                fuzz_tar.check_scan(expected, handed, result)

    def test_header_chains_read_alike_at_any_length(self) -> None:
        record = fuzz_tar.record("f", "a")
        for count in range(250, 450):
            with self.subTest(count=count):
                fuzz_tar.test_one(fuzz_tar.members(*[b"g0a"] * count, record))

    def test_expected_files_refuses(self) -> None:
        for key in ("too-deep", "link-escapes", "hardlink-mode", "fifo", "below-link"):
            with self.subTest(seed=key):
                self.assertIsNone(tar_rules.expected_files(self.members(key)))

    def test_contained_rejects_escape(self) -> None:
        tar_rules.check_contained("a/b", "../c")
        for name, target in (
            ("a", "../x"),
            ("a/b", "../../x"),
            ("a", "/x"),
            ("a", ".."),
        ):
            with self.subTest(target=target), self.assertRaises(ContractError):
                tar_rules.check_contained(name, target)

    def test_link_rule_refuses_late_climb(self) -> None:
        self.assertTrue(tar_rules.link_stays_inside("a/b", "./../x"))
        self.assertFalse(tar_rules.link_stays_inside("a/b", "x/../y"))
        self.assertFalse(tar_rules.link_stays_inside("a", "../x"))


class NamesOracleTest(unittest.TestCase):
    """The name key oracles reject a key that splits or keeps a spelling."""

    def test_idempotent_rejects_growing_key(self) -> None:
        fuzz_names.check_idempotent(name_key, "Jump")
        with self.assertRaises(ContractError):
            fuzz_names.check_idempotent(lambda segment: segment + "x", "Jump")

    def test_equivalents_reject_partial_keys(self) -> None:
        fuzz_names.check_equivalents(name_key, "Stra\u00dfe")

        def composed(text: str) -> str:
            return unicodedata.normalize("NFC", text)

        wrong: list[tuple[Callable[[str], str], str]] = [
            (str.lower, "Stra\u00dfe"),
            (str.casefold, "\u00e9"),
            (composed, "A"),
        ]
        for key, segment in wrong:
            with self.subTest(segment=segment), self.assertRaises(ContractError):
                fuzz_names.check_equivalents(key, segment)

    def test_equivalents_fold_the_documented_form(self) -> None:
        for segment in ("\u0345\u034f\u0301", "\u0345\u200d\u0301", "\u1fbc\u0323"):
            with self.subTest(segment=segment):
                fuzz_names.check_equivalents(name_key, segment)

    def test_ignorable_rejects_kept_code_point(self) -> None:
        fuzz_names.check_ignorable(name_key, "ab", "\u200d", 1)

        def keeps(text: str) -> str:
            return unicodedata.normalize("NFC", text).casefold()

        def holds(text: str) -> str:
            return name_key(text) + "\u200b"

        for key in (keeps, holds):
            with self.subTest(key=key.__name__), self.assertRaises(ContractError):
                fuzz_names.check_ignorable(key, "ab", "\u200d", 1)

    def test_path_key_rejects_wrong_tuple(self) -> None:
        segments = ["A", "b", "C"]
        fuzz_names.check_path_key(path_key, name_key, segments)

        def backwards(path: str) -> tuple[str, ...]:
            return path_key(path)[::-1]

        def merged(path: str) -> tuple[str, ...]:
            return (name_key(path),)

        def unkeyed(path: str) -> tuple[str, ...]:
            return tuple(path.split("/"))

        for keys in (backwards, merged, unkeyed):
            with self.subTest(keys=keys.__name__), self.assertRaises(ContractError):
                fuzz_names.check_path_key(keys, name_key, segments)


if __name__ == "__main__":
    _ = unittest.main()
