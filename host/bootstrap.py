"""Create the Host's own credential, idempotently.

The state directory holds exactly one secret: ``host.token`` (mode 0600), the
Host administrative credential. The Rust Host reads it from
``PROOFMESH_RUST_HOST_TOKEN``, which the entrypoint exports from this file.

Everything else is deliberately absent:

* no member roster — member credentials are issued by an administrator in the
  console and stored in the database as hashes; the Host verifies a bearer by
  looking its hash up in ``member_tokens``, so a static file would be a second,
  weaker copy of the same authority;
* no minted verifier token — a verifier is a separate deployment on a separate
  machine, and its token is issued by an administrator and placed by the
  operator in the verifier's own secret file, never in this directory.

The token is printed to stderr exactly once, at the moment it is generated. A
later start finds the file and stays silent: recreating a container must not
rotate a credential the team is already using.

The first-run marker of the previous model is gone with the roster it guarded:
"already bootstrapped" is now simply "``host.token`` exists", and the only
one-time output is the token itself.
"""

from __future__ import annotations

import argparse
import os
import secrets
import sys
from pathlib import Path

HOST_TOKEN = "host.token"

# 32 bytes of urlsafe base64 ≈ 256 bits of entropy; length is not the point, the
# token is compared as an opaque bearer and never parsed.
TOKEN_BYTES = 32


def _write_private(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` atomically, never leaving it group/world readable."""
    temporary = path.with_name("." + path.name + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)


def ensure_host_token(state: Path) -> tuple[Path, str | None]:
    """Create ``host.token`` when missing and return ``(path, freshly_minted)``.

    ``freshly_minted`` is the plaintext token only on the run that generated it;
    every later run returns ``None`` so nothing can print it again.
    """
    state.mkdir(parents=True, exist_ok=True)
    os.chmod(state, 0o700)

    path = state / HOST_TOKEN
    if path.exists():
        # Keep the existing credential byte for byte. Only re-tighten a mode a
        # bind-mounted state directory might have widened; never rewrite content.
        if path.stat().st_mode & 0o077:
            os.chmod(path, 0o600)
        return path, None

    token = secrets.token_urlsafe(TOKEN_BYTES)
    _write_private(path, token + "\n")
    return path, token


def first_run_message(path: Path, token: str) -> str:
    """The one and only rendering of the token. Kept separate so tests can count it."""
    lines = [
        "",
        "==> 已生成 Host 管理令牌（首启，仅显示这一次）",
        token,
        "    请立即保存，之后不会再次显示。",
        f"    文件：{path}（0600，仅 Host 容器可读）",
        "    成员令牌与 verifier 令牌由管理员在控制台发放，不在本机生成。",
        "",
    ]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Generate the Host administrative token on first start."
    )
    parser.add_argument("--state-dir", type=Path, required=True,
                        help="Host-private state directory (mode 0700)")
    args = parser.parse_args(argv)

    path, token = ensure_host_token(args.state_dir)
    if token is not None:
        # The only place this process ever writes the secret. Everything else
        # (logging, error messages, tracebacks) must stay token-free.
        sys.stderr.write(first_run_message(path, token))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
