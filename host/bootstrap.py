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

The token is printed to stderr exactly once, at the moment it is generated, and
that single notice also carries the console URL the administrator needs next:
``PROOFMESH_PUBLIC_URL`` (or, failing that, ``PROOFMESH_ORIGIN``) when set,
otherwise the address Compose publishes (``PROOFMESH_BIND`` +
``PROOFMESH_PORT``), or a pointer to ``docker compose port web 8080`` when
Docker selected a port range or an ephemeral port. A later start finds the file
and stays silent: recreating a container must not rotate a credential the team
is already using.

The first-run marker of the previous model is gone with the roster it guarded:
"already bootstrapped" is now simply "``host.token`` exists", and the only
one-time output is the token notice (token + console address).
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


def _console_base_url() -> str | None:
    public_url = os.getenv("PROOFMESH_PUBLIC_URL") or os.getenv("PROOFMESH_ORIGIN")
    if public_url:
        return public_url

    # Compose passes the published console port. A standalone Host uses 8788.
    port = os.getenv("PROOFMESH_PORT") or "8788"
    if not port.isdecimal() or int(port) == 0:
        return None  # A port range or an ephemeral port is selected by Docker.
    bind = (os.getenv("PROOFMESH_BIND") or "127.0.0.1").removeprefix("[").removesuffix("]")
    host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(bind, bind)
    if ":" in host:
        host = f"[{host}]"
    return f"http://{host}:{port}"


def first_run_message(path: Path, token: str, base_url: str | None) -> str:
    """The one and only rendering of the token. Kept separate so tests can count it."""
    lines = [
        "",
        "==> 已生成 Host 管理令牌（首启，仅显示这一次）",
        token,
        "    请立即保存，之后不会再次显示。",
        f"    文件：{path}（0600，仅 Host 容器可读）",
    ]
    if base_url is None:
        lines.append(
            "    控制台地址：在宿主机运行 docker compose port web 8080 查看发布端口，"
            "再打开控制台的 /admin"
        )
    else:
        lines.append(f"    控制台地址：{base_url.rstrip('/')}/admin")
    lines.extend([
        "    用该令牌登录控制台，在 /admin 发放成员令牌与 verifier 令牌（本机不再生成任何令牌）。",
        "",
    ])
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Generate the Host administrative token on first start."
    )
    parser.add_argument("--state-dir", type=Path, required=True,
                        help="Host-private state directory (mode 0700)")
    parser.add_argument("--base-url",
                        help="override the console URL printed with a freshly minted token")
    args = parser.parse_args(argv)

    path, token = ensure_host_token(args.state_dir)
    if token is not None:
        base_url = _console_base_url() if args.base_url is None else args.base_url
        # The only place this process ever writes the secret. Everything else
        # (logging, error messages, tracebacks) must stay token-free.
        sys.stderr.write(first_run_message(path, token, base_url))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
