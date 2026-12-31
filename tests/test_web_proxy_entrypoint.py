"""Check shell syntax, upstream validation, generated worker routes and Compose wiring."""

from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
import unittest

from web_proxy_support import EXPECTED_WORKER_ROUTES, INTERNAL_V1_ROUTES, ROOT, WebProxyTestCase


COMPOSE_FILE = ROOT / "compose.yml"
ENV_EXAMPLE = ROOT / ".env.example"


class WebProxyEntrypointTests(WebProxyTestCase):
    def test_entrypoint_shell_syntax_is_valid(self):
        env = {k: v for k, v in os.environ.items() if k != "BASH_ENV"}
        with TemporaryDirectory(prefix="pm-sh-check-") as tmp:
            script = Path(tmp) / "web-entrypoint.sh"
            script.write_text(self.entrypoint, encoding="utf-8", newline="\n")
            for shell in ("sh", "bash"):
                with self.subTest(shell=shell):
                    proc = subprocess.run(
                        [shell, "-n", str(script)],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=10,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_entrypoint_accepts_valid_upstreams_and_emits_12_worker_routes(self):
        for upstream in (
            "verifier:8792",
            "127.0.0.1:8792",
            "[::1]:8792",
            "[2001:db8::1]:8792",
            "verifier-1.internal:443",
            "a:1",
            "host.local:65535",
        ):
            with self.subTest(upstream=upstream):
                proc, root = self._run_entrypoint(upstream)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(
                    (root / "caddy.args").read_text(encoding="utf-8").splitlines(),
                    ["run", "--config", "/etc/caddy/Caddyfile", "--adapter", "caddyfile"],
                )
                matchers_txt = (root / "caddy/verifier-matchers.caddy").read_text(encoding="utf-8")
                routes_txt = (root / "caddy/verifier.caddy").read_text(encoding="utf-8")

                # Parse exact path list from @workerPost and @workerNotPost.
                post_paths = re.search(
                    r"@workerPost\s*\{\s*path\s+([^\n]+)\n\s*method POST", matchers_txt
                )
                not_post_paths = re.search(
                    r"@workerNotPost\s*\{\s*path\s+([^\n]+)\n\s*not method POST", matchers_txt
                )
                self.assertIsNotNone(post_paths)
                self.assertIsNotNone(not_post_paths)
                self.assertEqual(tuple(post_paths.group(1).split()), EXPECTED_WORKER_ROUTES)
                self.assertEqual(tuple(not_post_paths.group(1).split()), EXPECTED_WORKER_ROUTES)
                self.assertEqual(len(EXPECTED_WORKER_ROUTES), 12)
                for internal in INTERNAL_V1_ROUTES:
                    self.assertNotIn(internal, post_paths.group(1).split())

                self.assertIn("max_size 65536", routes_txt)
                self.assertIn("reverse_proxy {$PROOFMESH_VERIFIER_UPSTREAM}", routes_txt)
                self.assertIn("header Allow POST", routes_txt)
                self.assertIn("respond 405", routes_txt)

    def test_entrypoint_unconfigured_verifier_emits_json_404(self):
        for value in (None, ""):
            with self.subTest(value=value):
                proc, root = self._run_entrypoint(value)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                matchers_txt = (root / "caddy/verifier-matchers.caddy").read_text(encoding="utf-8")
                routes_txt = (root / "caddy/verifier.caddy").read_text(encoding="utf-8")
                self.assertIn("@v1All path /v1 /v1/*", matchers_txt)
                self.assertIn('header Content-Type "application/json; charset=utf-8"', routes_txt)
                self.assertIn('header Cache-Control "no-store"', routes_txt)
                self.assertIn('`{"error":"verifier_not_configured"}` 404', routes_txt)

    def test_entrypoint_rejects_malformed_and_multiline_upstreams(self):
        bad_values = (
            "verifier:8792\nreverse_proxy evil:80",
            "verifier:8792\n",
            "\nverifier:8792",
            "verifier:8792\r",
            "verifier:8792 { }",
            "http://verifier:8792",
            "verifier",
            "verifier:8791",
            "verifier:0",
            "verifier:08792",
            "verifier:65536",
            "verifier:99999",
            "-verifier:8792",
            "..:8792",
            "[]:8792",
            "[::1]",
            "verifier:abc",
        )
        for bad in bad_values:
            with self.subTest(bad=bad):
                proc, root = self._run_entrypoint(bad)
                self.assertEqual(proc.returncode, 2, f"expected exit 2 for {bad!r}")
                self.assertIn("invalid PROOFMESH_VERIFIER_UPSTREAM", proc.stderr)
                self.assertFalse((root / "caddy.args").exists())

    def test_rejects_bad_host_before_caddy(self):
        for host in ("", "host:0", "host:90000", "host:8788\nrespond 200", "http://host:8788"):
            proc, root = self._run_entrypoint(None, host)
            self.assertEqual(proc.returncode, 2)
            self.assertFalse((root / "caddy.args").exists())

    def test_compose_and_env_example_wire_verifier_upstream(self):
        compose = COMPOSE_FILE.read_text(encoding="utf-8")
        env_example = ENV_EXAMPLE.read_text(encoding="utf-8")
        self.assertIn(
            "PROOFMESH_VERIFIER_UPSTREAM: ${PROOFMESH_VERIFIER_UPSTREAM:-}",
            compose,
        )
        # Only web service should declare PROOFMESH_VERIFIER_UPSTREAM as an env key.
        key_matches = re.findall(r"^\s+PROOFMESH_VERIFIER_UPSTREAM:", compose, re.MULTILINE)
        self.assertEqual(len(key_matches), 1)
        web_section = compose.split("\n  web:\n", 1)[1].split("\nvolumes:\n", 1)[0]
        self.assertIn("PROOFMESH_VERIFIER_UPSTREAM: ${PROOFMESH_VERIFIER_UPSTREAM:-}", web_section)
        self.assertIn("#PROOFMESH_VERIFIER_UPSTREAM=", env_example)


if __name__ == "__main__":
    unittest.main()
