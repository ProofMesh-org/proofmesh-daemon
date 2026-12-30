#!/usr/bin/env python3
"""Fail early if a literal Rust include in an Engine checkout is missing from the Host build context."""
from pathlib import Path, PurePosixPath
import re
import sys

DAEMON = Path(__file__).resolve().parents[1]
LITERAL_INCLUDE = re.compile(r'\binclude(?:_str|_bytes)?!\s*\(\s*"([^"\n]+)"')
COPY_DIR = re.compile(r"^COPY\s+(\S+)\s+(/src/\S+|\./\S+)$", re.MULTILINE)


def build_context_roots(dockerfile):
    roots = []
    for source, dest in COPY_DIR.findall(dockerfile):
        # Host Dockerfile WORKDIR is /src/rust. Only count copies that
        # preserve the same repo-relative location used by Rust include!.
        target = PurePosixPath(dest)
        if not target.is_absolute():
            target = PurePosixPath("/src/rust") / target
        if target == PurePosixPath("/src") / source:
            roots.append(PurePosixPath(source))
    return roots


def check(engine):
    engine = engine.resolve()
    roots = build_context_roots((DAEMON / "host/Dockerfile").read_text())
    crates = engine / "rust/crates"
    # Host and its local library dependencies live under rust/crates.
    # Standalone integration tests and tool binaries are not built by -p pm-host.
    sources = list(crates.glob("*/build.rs"))
    sources += [
        path for crate in crates.iterdir() if crate.is_dir()
        for path in (crate / "src").rglob("*.rs")
        if not any(part == "tests" for part in path.relative_to(crate).parts)
        and path.name != "tests.rs" and not path.name.endswith("_tests.rs")
    ]
    if not sources:
        raise ValueError(f"{engine.name}: no Rust crate sources")
    includes = set()
    for source in sources:
        for relative in LITERAL_INCLUDE.findall(source.read_text(encoding="utf-8")):
            target = (source.parent / relative).resolve()
            try:
                repo_path = PurePosixPath(target.relative_to(engine))
            except ValueError:
                raise ValueError(f"{source.relative_to(engine)}: include escapes the Engine checkout") from None
            if not target.is_file():
                raise ValueError(f"{source.relative_to(engine)}: missing include {repo_path}")
            if not any(repo_path.is_relative_to(root) for root in roots):
                raise ValueError(f"{source.relative_to(engine)}: {repo_path} not copied into Host image")
            includes.add(repo_path)
    print(f"{engine.name}: {len(includes)} literal compile inputs exist and are copied")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit("usage: check_host_build_context.py ENGINE_CHECKOUT [ENGINE_CHECKOUT ...]")
    for directory in sys.argv[1:]:
        check(Path(directory))
