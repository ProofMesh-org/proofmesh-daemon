"""Regression tests for web/Dockerfile composite proxy, entrypoint, and Compose wiring.

Validates the composite T03 + T05 (SEAM-03) + T08 + T09 contract embedded in
``web/Dockerfile`` using isolated fixtures. The live tests require Caddy:

* base-image digest pinning build-args/markers, non-root UID 1000 hardening, and
  baseline security response headers;
* real POSIX ``sh`` execution of the embedded ``web-entrypoint.sh`` across unset,
  valid IPv4/hostname/IPv6, and malformed/injection ``PROOFMESH_VERIFIER_UPSTREAM``
  values;
* all 12 allowed ``POST /v1/*`` worker routes (including permanent ``/v1/enroll``
  and T05 ``/v1/runner-payload``), ``405 Allow: POST`` for non-POST, and JSON
  ``404`` isolation for internal ``/v1/*`` endpoints;
* ``/auth/github/account`` HTML vs JSON negotiation with
  ``Cache-Control: no-store`` and ``Vary: Accept``;
* ``/install.sh`` / ``/install.ps1`` Host passthrough, removal of dead
  ``/client.pyz*`` / ``/client-bundle.json`` / ``/.well-known/*`` Host proxies,
  and ``@spa`` allowlist vs ``404`` unknown-probe handling;
* Caddy v2 structural invariants (balanced braces, site-level-only named
  matchers, zero unused/undefined matchers, consecutive ``handle`` blocks).
"""

from __future__ import annotations

import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import secrets
import shutil
import socket
import threading
import time
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[1]
DOCKERFILE = ROOT / "web/Dockerfile"
COMPOSE_FILE = ROOT / "compose.yml"
ENV_EXAMPLE = ROOT / ".env.example"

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


def _strip_comment(line: str) -> str:
    stripped = line.strip()
    if stripped.startswith("#"):
        return ""
    return stripped


def _extract_site_block(caddyfile: str, site_addr: str = ":8080") -> str:
    lines = caddyfile.splitlines()
    start = None
    for idx, line in enumerate(lines):
        if line.strip() == f"{site_addr} {{":
            start = idx + 1
            break
    if start is None:
        raise AssertionError(f"site block {site_addr} not found")
    depth = 1
    body: list[str] = []
    for line in lines[start:]:
        code = _strip_comment(line)
        opens = code.count("{")
        closes = code.count("}")
        if depth + opens - closes == 0:
            return "\n".join(body) + "\n"
        depth += opens - closes
        body.append(line)
    raise AssertionError(f"unterminated site block {site_addr}")


def _extract_block(text: str, header_prefix: str) -> str:
    lines = text.splitlines()
    start = None
    for idx, line in enumerate(lines):
        if _strip_comment(line) == f"{header_prefix} {{":
            start = idx + 1
            break
    if start is None:
        raise AssertionError(f"block {header_prefix!r} not found")
    depth = 1
    body: list[str] = []
    for line in lines[start:]:
        code = _strip_comment(line)
        opens = code.count("{")
        closes = code.count("}")
        if depth + opens - closes == 0:
            return "\n".join(body) + "\n"
        depth += opens - closes
        body.append(line)
    raise AssertionError(f"unterminated block {header_prefix!r}")


def _parse_site_matchers(site_body: str) -> dict[str, str]:
    """Return site-level named matcher definitions and assert none are nested."""
    matchers: dict[str, str] = {}
    depth = 0
    current_name: str | None = None
    current_lines: list[str] = []

    for line in site_body.splitlines():
        code = _strip_comment(line)
        if not code:
            continue
        if current_name is not None:
            current_lines.append(code)
            depth += code.count("{") - code.count("}")
            if depth == 0:
                matchers[current_name] = "\n".join(current_lines)
                current_name = None
                current_lines = []
            continue

        if code.startswith("@"):
            if depth != 0:
                raise AssertionError(
                    f"Caddy v2 forbids named matcher definition inside nested block: {code}"
                )
            name = code.split()[0]
            if name in matchers:
                raise AssertionError(f"duplicate named matcher {name}")
            if code.endswith("{"):
                current_name = name
                current_lines = [code]
                depth = 1
            else:
                matchers[name] = code
            continue

        depth += code.count("{") - code.count("}")
        if depth < 0:
            raise AssertionError(f"unbalanced closing brace at: {code}")

    if depth != 0 or current_name is not None:
        raise AssertionError("unbalanced braces in site block")
    return matchers


class Upstream(BaseHTTPRequestHandler):
    def handle_request(self):
        size = int(self.headers.get("Content-Length", 0))
        if len(self.rfile.read(size)) != size:
            return
        self.server.requests.append((self.path, self.headers.get("Authorization")))
        self.send_response(200)
        self.end_headers()
        self.wfile.write(f"{self.server.role} {self.command} {self.path}".encode())

    do_GET = do_POST = handle_request

    def log_message(self, *args):
        pass


@unittest.skipUnless(shutil.which("caddy"), "install Caddy for live proxy tests")
class LiveProxyTests(unittest.TestCase):
    def upstream(self, role, requests=None):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
        server.role = role
        server.requests = requests if requests is not None else []
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        return f"127.0.0.1:{server.server_port}"

    def start(self, enabled=True, *, overrides=None):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        static = root / "www"
        for name in ("index.html", "assets/app.js", "bootstrap.js", "client/v3/install.sh"):
            path = static / name
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_text(name)
        env = {"PATH": os.environ["PATH"], "HOME": str(root), **(overrides or {})}
        if "PROOFMESH_UPSTREAM" not in env:
            env["PROOFMESH_UPSTREAM"] = self.upstream("host")
        if "PROOFMESH_VERIFIER_UPSTREAM" not in env:
            env["PROOFMESH_VERIFIER_UPSTREAM"] = self.upstream("worker") if enabled else ""
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]
        dockerfile = DOCKERFILE.read_text()
        script = extract_heredoc(dockerfile, "SH", "/usr/local/bin/web-entrypoint.sh")
        config = extract_heredoc(dockerfile, "CADDY", "/etc/caddy/Caddyfile")
        config = config.replace(":8080 {", f"http://127.0.0.1:{self.port} {{\n bind 127.0.0.1").replace("/srv", str(static))
        (root / "Caddyfile").write_text(config.replace("/tmp/caddy", str(root / "caddy")))
        script = script.replace("/etc/caddy/Caddyfile", str(root / "Caddyfile"))
        script = script.replace("/tmp/caddy", str(root / "caddy"))
        proc = subprocess.Popen(["sh", "-c", script], env=env, cwd=root,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        def stop():
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                self.fail("Caddy did not drain on SIGTERM")
        self.addCleanup(stop)
        deadline = time.monotonic() + 5
        while proc.poll() is None and time.monotonic() < deadline:
            try:
                self.request("GET", "/healthz", 200)
                return
            except ConnectionRefusedError:
                time.sleep(0.05)
        self.fail("Caddy failed to become ready")

    def request(self, method, path, expected, *, accept="*/*", data=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request(method, path, body=data, headers={"Accept": accept, **(headers or {})})
            response = conn.getresponse()
            body = response.read()
            self.assertEqual(response.status, expected, f"{method} {path}: HTTP {response.status}")
            return response.headers, body
        finally:
            conn.close()

    def test_bearer_goes_directly_to_host_and_worker_despite_ambient_proxy(self):
        proxy_requests, host_requests, worker_requests = [], [], []
        proxy = "http://" + self.upstream("proxy", proxy_requests)
        # Go automatically bypasses proxies for localhost and 127/8. On Linux,
        # dialing 0.0.0.0 reaches the loopback fixture without that exemption.
        host = self.upstream("host", host_requests).replace("127.0.0.1", "0.0.0.0")
        worker = self.upstream("worker", worker_requests).replace("127.0.0.1", "0.0.0.0")
        self.start(overrides={
            "PROOFMESH_UPSTREAM": host, "PROOFMESH_VERIFIER_UPSTREAM": worker,
            "HTTP_PROXY": proxy, "HTTPS_PROXY": proxy, "http_proxy": proxy, "https_proxy": proxy,
            "NO_PROXY": "unrelated.invalid", "no_proxy": "unrelated.invalid",
        })
        for method, path, target in (("GET", "/api/health", host_requests),
                                     ("POST", "/v1/claim", worker_requests)):
            bearer = "Bearer " + secrets.token_hex(24)
            self.request(method, path, 200, headers={"Authorization": bearer})
            self.assertEqual(len(proxy_requests), 0, "ambient proxy received internal traffic")
            self.assertTrue(target == [(path, bearer)], "expected authenticated direct request")

    def test_account_rejects_unacceptable_html(self):
        self.start(enabled=False)
        for accept, spa in (
            ("application/json, TEXT/HTML;q=0", False),
            ("text/html; charset=utf-8; Q=0.000, */*", False),
            ("text/html;q=0.5", True),
            ("text/html, application/json", False),
            ("text/html, application/json;q=0", True),
            ("application/json; note=text/html", False),
        ):
            with self.subTest(accept=accept):
                headers, body = self.request("GET", "/auth/github/account", 200, accept=accept)
                self.assertIn("Accept", headers["Vary"])
                self.assertEqual(body, b"index.html" if spa else b"host GET /auth/github/account")

    def test_worker_methods_body_limit_and_internal_isolation(self):
        self.start()
        for route in EXPECTED_WORKER_ROUTES:
            _, body = self.request("POST", route, 200, data=b"{}")
            self.assertEqual(body, f"worker POST {route}".encode())
            for method in ("GET", "HEAD", "PUT", "DELETE"):
                headers, _ = self.request(method, route, 405)
                self.assertEqual(headers["Allow"], "POST")
                self.assertEqual(headers["Cache-Control"], "no-store")
        for route in INTERNAL_V1_ROUTES:
            for method in ("GET", "POST"):
                headers, body = self.request(method, route, 404)
                self.assertEqual(headers.get_content_type(), "application/json")
                self.assertEqual(json.loads(body)["error"], "not_found")
        self.request("POST", "/v1/start", 200, data=b"a" * 65536)
        self.request("POST", "/v1/start", 413, data=b"a" * 65537)

    def test_disabled_worker_and_host_routes(self):
        self.start(enabled=False)
        for route in (*EXPECTED_WORKER_ROUTES, *INTERNAL_V1_ROUTES):
            headers, body = self.request("POST", route, 404)
            self.assertEqual(headers.get_content_type(), "application/json")
            self.assertEqual(headers["Cache-Control"], "no-store")
            self.assertEqual(json.loads(body)["error"], "verifier_not_configured")
        for route in ("/install.sh", "/install.ps1", "/api/health", "/api/tasks/L-001", "/mcp"):
            self.assertEqual(self.request("GET", route, 200)[1], f"host GET {route}".encode())
        for path in ("start", "callback", "session", "logout", "device/start", "device/poll"):
            headers, body = self.request("GET", "/auth/github/" + path, 200)
            self.assertEqual(headers["Cache-Control"], "no-store")
            self.assertEqual(body, f"host GET /auth/github/{path}".encode())
        self.assertEqual(self.request("GET", "/auth/unknown", 404)[0]["Cache-Control"], "no-store")
        for method, accept, spa in (
            ("GET", "text/html", True), ("GET", "text/html,application/xhtml+xml", True),
            ("GET", "TEXT/HTML; charset=utf-8", True), ("GET", "application/json", False),
            ("GET", "*/*", False), ("POST", "text/html", False), ("POST", "*/*", False),
        ):
            headers, body = self.request(method, "/auth/github/account", 200, accept=accept)
            self.assertEqual(headers["Cache-Control"], "no-store")
            self.assertIn("Accept", headers["Vary"])
            self.assertEqual(body, b"index.html" if spa else f"host {method} /auth/github/account".encode())

    def test_spa_static_and_unknown_paths(self):
        self.start()
        for route in ("/", "/welcome", "/monitor", "/admin", "/live", "/status", "/account",
                      "/account/tokens", "/notices", "/notices/42", "/workbench", "/workbench/L-001",
                      "/tasks", "/tasks/L-001", "/join", "/join/form", "/projects",
                      "/projects/parity-lab-1218", "/projects/parity-lab-1218/work/w1",
                      "/projects/parity-lab-1218/deliveries/d1"):
            headers, body = self.request("GET", route, 200)
            self.assertEqual(body, b"index.html")
            self.assertEqual(headers["Cache-Control"], "no-store")
        for name in ("assets/app.js", "client/v3/install.sh", "index.html", "bootstrap.js"):
            headers, body = self.request("GET", "/" + name, 200)
            self.assertEqual(body, name.encode())
            if name in ("index.html", "bootstrap.js"):
                self.assertEqual(headers["Cache-Control"], "no-store")
            if name.startswith("assets/"):
                self.assertIn("immutable", headers["Cache-Control"])
        for path in ("/openapi.json", "/deep/route", "/patrol", "/metrics", "/internal",
                     "/internal/verifiers", "/assets/missing.js", "/client.pyz", "/client.pyz.sha256",
                     "/client-bundle.json", "/.well-known/oauth-protected-resource",
                     "/.well-known/oauth-authorization-server"):
            self.request("GET", path, 404)


class WebProxyContractTests(unittest.TestCase):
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

    def _expand_caddyfile(self, verifier_upstream: str | None) -> str:
        proc, root = self._run_entrypoint(verifier_upstream)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        caddy_dir = root / "caddy"
        matchers_inc = (caddy_dir / "verifier-matchers.caddy").read_text(encoding="utf-8")
        routes_inc = (caddy_dir / "verifier.caddy").read_text(encoding="utf-8")
        expanded = self.caddyfile.replace(
            "\timport /tmp/caddy/verifier-matchers.caddy", matchers_inc.rstrip("\n")
        )
        expanded = expanded.replace(
            "\t\timport /tmp/caddy/verifier.caddy", routes_inc.rstrip("\n")
        )
        return expanded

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

    def test_dockerfile_hardening_and_pinning_markers(self):
        self.assertIn("ARG NODE_IMAGE=node:22-alpine", self.dockerfile)
        self.assertIn("ARG CADDY_IMAGE=caddy:2-alpine", self.dockerfile)
        self.assertIn("FROM ${NODE_IMAGE} AS build", self.dockerfile)
        self.assertIn("FROM ${CADDY_IMAGE} AS runtime", self.dockerfile)
        self.assertIn("addgroup -g 1000 -S caddy", self.dockerfile)
        self.assertIn("adduser -u 1000 -S -G caddy", self.dockerfile)
        self.assertIn("COPY --from=build --chown=1000:1000 /src/dist /srv", self.dockerfile)
        self.assertIn("XDG_CONFIG_HOME=/tmp/caddy/config", self.dockerfile)
        self.assertIn("XDG_DATA_HOME=/tmp/caddy/data", self.dockerfile)
        self.assertIn("USER 1000:1000", self.dockerfile)
        self.assertIn('ENTRYPOINT ["/usr/local/bin/web-entrypoint.sh"]', self.dockerfile)

        # Baseline security headers (T03 + T08 + T09).
        for directive in (
            'X-Content-Type-Options "nosniff"',
            'X-Frame-Options "DENY"',
            'Referrer-Policy "strict-origin-when-cross-origin"',
            'Permissions-Policy "camera=(), microphone=(), geolocation=()"',
            "Content-Security-Policy \"default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: https://github.com https://avatars.githubusercontent.com; font-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'\"",
            "-Server",
            "max_size 16777216",
            "max_size 4194304",
            "max_size 65536",
        ):
            self.assertIn(directive, self.caddyfile)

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

    def test_caddyfile_structural_invariants_in_both_modes(self):
        for upstream in (None, "verifier:8792"):
            with self.subTest(upstream=upstream):
                expanded = self._expand_caddyfile(upstream)
                site_body = _extract_site_block(expanded, ":8080")
                matchers = _parse_site_matchers(site_body)

                # All matchers used inside the site block must be defined at site level,
                # and every defined matcher must actually be referenced.
                route_body = _extract_block(site_body, "route")
                referenced = set(re.findall(r"(?<!\S)@[A-Za-z0-9_]+", route_body))
                self.assertEqual(referenced, set(matchers.keys()))

                # Inside outer route {}, all handle blocks must be strictly consecutive.
                top_directives: list[str] = []
                depth = 0
                for line in route_body.splitlines():
                    code = _strip_comment(line)
                    if not code:
                        continue
                    if depth == 0:
                        top_directives.append(code.split()[0])
                    depth += code.count("{") - code.count("}")
                self.assertEqual(depth, 0)
                first_handle = top_directives.index("handle")
                self.assertTrue(
                    all(d == "handle" for d in top_directives[first_handle:]),
                    f"non-handle directive interleaved after first handle: {top_directives}",
                )

                # Both @spa and @accountPage wrap rewrite + no-store + file_server in nested route {}.
                for block_name in ("handle @spa", "handle @accountPage"):
                    block = _extract_block(route_body, block_name)
                    inner_route = _extract_block(block, "route")
                    self.assertIn("rewrite * /index.html", inner_route)
                    self.assertIn('header Cache-Control "no-store"', inner_route)
                    self.assertIn("file_server", inner_route)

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
