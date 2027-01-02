#!/usr/bin/env python3
"""Print the Edge commit pinned for PMEV builds."""

import re
import sys
from pathlib import Path


def read_pin(path: Path | str = Path(__file__).with_name("edge.sha")) -> str:
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise ValueError("edge.sha must be a regular file")
    with path.open("rb") as source:
        commit = source.read(42).removesuffix(b"\n")
    if not re.fullmatch(rb"[0-9a-f]{40}", commit) or commit == b"0" * 40:
        raise ValueError("expected a nonzero lowercase 40-digit commit SHA")
    return commit.decode("ascii")


if __name__ == "__main__":
    if len(sys.argv) != 1:
        sys.exit("usage: python3 pmev/pin.py")
    try:
        print(read_pin())
    except (OSError, ValueError):
        sys.exit("Cannot read a valid Edge commit from pmev/edge.sha")
