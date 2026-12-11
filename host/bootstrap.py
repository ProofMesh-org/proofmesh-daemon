"""Generate the credentials a fresh Host needs, idempotently.

Two artefacts land in the state directory, both mode 0600:

* ``host.token`` — the operator credential. The Rust Host reads it from
  ``PROOFMESH_RUST_HOST_TOKEN``, which the entrypoint exports from this file.
* ``tokens.json`` — the static member roster the Host reads from
  ``PROOFMESH_TOKENS_FILE``. Its format is the one the Rust Host parses:
  ``{"<secret>": {"member_id": ..., "role": ..., "roles": [...]}}``.

The local verifier node gets its own entry here, so the verifier container can run
inside the same compose stack without an out-of-band enrolment step.

Nothing is regenerated when the files already exist: recreating a container must
not invalidate credentials the team is already using. ``--first-run-notice`` prints
the one-time bootstrap instructions and then leaves a marker so a restart stays
quiet.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
from pathlib import Path

HOST_TOKEN = "host.token"
VERIFIER_TOKEN = "verifier.token"
ROSTER = "tokens.json"
NOTICE = "first-run.done"

LOCAL_MEMBER = "local-verifier"
LOCAL_ROLE = "draft_verifier"


def _write_private(path: Path, text: str) -> None:
    temporary = path.with_name("." + path.name + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)


def _read_roster(path: Path) -> dict:
    if not path.exists():
        return {}
    raw = path.read_text(encoding="utf-8").strip()
    if not raw:
        return {}
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise SystemExit(f"{path} is not a JSON object; refusing to overwrite it")
    return data


def bootstrap(state: Path) -> dict:
    """Create what is missing and return the resulting paths."""
    state.mkdir(parents=True, exist_ok=True)
    os.chmod(state, 0o700)

    host_token = state / HOST_TOKEN
    if not host_token.exists():
        _write_private(host_token, secrets.token_urlsafe(32) + "\n")

    verifier_token = state / VERIFIER_TOKEN
    if not verifier_token.exists():
        _write_private(verifier_token, secrets.token_urlsafe(32) + "\n")

    roster_path = state / ROSTER
    roster = _read_roster(roster_path)
    secret = verifier_token.read_text(encoding="utf-8").strip()
    if secret and secret not in roster:
        roster[secret] = {"member_id": LOCAL_MEMBER, "role": LOCAL_ROLE,
                          "roles": [LOCAL_ROLE]}
        _write_private(roster_path, json.dumps(roster, indent=2, sort_keys=True) + "\n")
    elif not roster_path.exists():
        _write_private(roster_path, "{}\n")

    # The Host rejects a roster that other users can read; keep the invariant here
    # so a bind-mounted state directory cannot silently weaken it.
    for path in (host_token, verifier_token, roster_path):
        if path.stat().st_mode & 0o077:
            os.chmod(path, 0o600)
    return {"host": host_token, "verifier": verifier_token, "roster": roster_path}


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


def first_run_notice(state: Path, base_url: str | None) -> int:
    marker = state / NOTICE
    if marker.exists():
        return 0
    print("", file=sys.stderr)
    print("ProofMesh 首次启动完成。管理员接入：", file=sys.stderr)
    print(f"  1. 导入 Host 令牌：{state / HOST_TOKEN}（0600，勿贴到聊天或日志）", file=sys.stderr)
    if base_url is None:
        print("  2. 在宿主机运行 docker compose port web 8080 查看发布端口，再打开控制台的 /admin 创建团队邀请码",
              file=sys.stderr)
    else:
        print(f"  2. 打开 {base_url.rstrip('/')}/admin 创建团队邀请码", file=sys.stderr)
    print("  3. 本机验证节点已用独立令牌登记在 tokens.json 中", file=sys.stderr)
    print("", file=sys.stderr)
    _write_private(marker, "1\n")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--first-run-notice", action="store_true",
                        help="print the one-time admin bootstrap notice and exit")
    parser.add_argument("--base-url", help="override the console URL in the first-run notice")
    args = parser.parse_args(argv)
    if args.first_run_notice:
        base_url = _console_base_url() if args.base_url is None else args.base_url
        return first_run_notice(args.state_dir, base_url)
    bootstrap(args.state_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
