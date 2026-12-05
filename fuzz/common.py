# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""What the fuzz harnesses under fuzz/ share; none of it needs Atheris.

Each harness passes its argv through fuzz_argv, which adds a directory
of its seeds, and runs the code under test through capture, which
records what it prints on a strict UTF-8 stream, as a runner's stdout
is. check_refusal holds every refusal to the one-line '::error::'
contract of scripts/manifest_schema.py.
"""

from __future__ import annotations

import io
import os
import re
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stdout
from dataclasses import dataclass
from typing import Generic, TypeVar

from scripts.manifest_schema import ManifestError

T = TypeVar("T")

ESCAPES = {"%25": "%", "%0D": "\r", "%0A": "\n"}
ESCAPE_RE = re.compile("%(?:25|0D|0A)")


class ContractError(AssertionError):
    """Raised when the code under test breaks the contract a harness checks."""


def fuzz_argv(argv: Sequence[str], seeds: Mapping[str, bytes]) -> list[str]:
    """Return argv for atheris.Setup, with a directory of seeds appended.

    When an argument names an existing file, libFuzzer runs the named
    inputs once and argv is returned unchanged. Otherwise the seeds are
    written to a new temporary directory, which goes after any
    directories given, so libFuzzer keeps new inputs in the first one.
    """
    if any(os.path.isfile(arg) for arg in argv[1:]):
        return list(argv)
    directory = tempfile.mkdtemp(prefix="fuzz-seeds-")
    for name, data in seeds.items():
        with open(os.path.join(directory, name), "wb") as handle:
            _ = handle.write(data)
    return [*argv, directory]


@dataclass
class Outcome(Generic[T]):
    """What one call returned or the ManifestError it raised, and its output."""

    result: T | None
    error: ManifestError | None
    output: str


def capture(call: Callable[[], T]) -> Outcome[T]:
    """Run call, recording its stdout on a strict UTF-8 stream.

    Only ManifestError, the documented refusal, is caught; any other
    exception escapes, and with it the input that caused it. A print
    that cannot be encoded as UTF-8 raises UnicodeEncodeError here, as
    it would on the runner.
    """
    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding="utf-8", errors="strict", newline="")
    result: T | None = None
    error: ManifestError | None = None
    with redirect_stdout(stream):
        try:
            result = call()
        except ManifestError as refused:
            error = refused
    stream.flush()
    output = raw.getvalue().decode("utf-8")
    _ = stream.detach()
    return Outcome(result, error, output)


def unescape(payload: str) -> str:
    """Undo the workflow-command escapes '%25', '%0D' and '%0A'.

    Fails on any other '%', which an escaped message cannot hold.
    """
    if "%" in ESCAPE_RE.sub("", payload):
        raise ContractError(f"unescaped '%' in {payload!r}")
    return ESCAPE_RE.sub(lambda match: ESCAPES[match.group(0)], payload)


def printable(message: str) -> str:
    """Return message with each lone surrogate spelled as a backslash escape."""
    return "".join(
        f"\\u{ord(char):04x}" if 0xD800 <= ord(char) <= 0xDFFF else char
        for char in message
    )


def check_refusal(output: str, message: str) -> None:
    """Fail unless output is the one '::error::' line fail() documents.

    scripts/manifest_schema.py: fail() prints "message as one
    '::error::' line"; "The printed copy is escaped, so a path holding
    a newline cannot start a second workflow command", and "A lone
    surrogate ... is printed as a backslash escape".
    """
    prefix = "::error::"
    if not output.startswith(prefix) or not output.endswith("\n"):
        raise ContractError(f"refusal printed {output!r}, not one '::error::' line")
    payload = output[len(prefix) : -1]
    if "\n" in payload or "\r" in payload:
        raise ContractError(f"refusal printed more than one line: {output!r}")
    if unescape(payload) != printable(message):
        raise ContractError(f"refusal printed {payload!r} for {message!r}")


def check_silent(output: str) -> None:
    """Fail unless an accepted input printed nothing."""
    if output:
        raise ContractError(f"accepted input printed {output!r}")
