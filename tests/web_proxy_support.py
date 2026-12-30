"""Shared route expectations and isolated fixtures for the embedded web entrypoint."""

from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[1]
DOCKERFILE = ROOT / "web/Dockerfile"

EXPECTED_WORKER_ROUTES = (
    "/v1/capacity",
    "/v1/resource-claim",
    "/v1/start",
    "/v1/decline",
    "/v1/claim",
    "/v1/payload",
    "/v1/runner-payload",
    "/v1/renew",
    "/v1/complete",
    "/v1/enroll",
    "/v1/draft/enroll",
    "/v1/draft/plan",
)

INTERNAL_V1_ROUTES = (
    "/v1",
    "/v1/dispatch-ack",
    "/v1/enqueue",
    "/v1/enqueue-lean",
    "/v1/enqueue-runner",
    "/v1/status",
    "/v1/stats",
    "/v1/workers/unquarantine",
)


def extract_heredoc(dockerfile_text: str, marker: str, target_path: str) -> str:
    pattern = re.compile(
        rf"^COPY[^\n]*<<'{re.escape(marker)}'\s+{re.escape(target_path)}\n"
        rf"(.*?)\n{re.escape(marker)}$",
        re.MULTILINE | re.DOTALL,
    )
    match = pattern.search(dockerfile_text)
    if not match:
        raise AssertionError(f"heredoc <<'{marker}' for {target_path} not found in web/Dockerfile")
    return match.group(1) + "\n"


class WebProxyTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.dockerfile = DOCKERFILE.read_text(encoding="utf-8")
        cls.entrypoint = extract_heredoc(cls.dockerfile, "SH", "/usr/local/bin/web-entrypoint.sh")
        cls.caddyfile = extract_heredoc(cls.dockerfile, "CADDY", "/etc/caddy/Caddyfile")

    def _run_entrypoint(self, verifier_upstream: str | None, host="host:8788") -> tuple[subprocess.CompletedProcess, Path]:
        tmpdir = TemporaryDirectory(prefix="pm-web-entrypoint-")
        self.addCleanup(tmpdir.cleanup)
        root = Path(tmpdir.name)
        caddy_dir = root / "caddy"
        script = root / "web-entrypoint.sh"
        # Redirect /tmp/caddy to an isolated test directory while executing the
        # exact entrypoint logic verbatim under POSIX sh.
        script.write_text(
            self.entrypoint.replace("/tmp/caddy", str(caddy_dir)),
            encoding="utf-8",
            newline="\n",
        )
        script.chmod(0o755)

        stub_bin = root / "bin"
        stub_bin.mkdir()
        args_file = root / "caddy.args"
        caddy_stub = stub_bin / "caddy"
        caddy_stub.write_text(
            f"#!/bin/sh\nprintf '%s\\n' \"$@\" > {args_file}\n",
            encoding="utf-8",
            newline="\n",
        )
        caddy_stub.chmod(0o755)

        env = {
            "PATH": f"{stub_bin}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}",
            "PROOFMESH_UPSTREAM": host,
        }
        if verifier_upstream is not None:
            env["PROOFMESH_VERIFIER_UPSTREAM"] = verifier_upstream

        proc = subprocess.run(
            ["sh", str(script)],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        return proc, root
