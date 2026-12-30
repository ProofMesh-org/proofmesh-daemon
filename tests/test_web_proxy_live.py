"""Exercise the real Caddy proxy against local Host and worker HTTP fixtures."""

from __future__ import annotations

import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
from tempfile import TemporaryDirectory
import threading
import time
import unittest

from web_proxy_support import DOCKERFILE, EXPECTED_WORKER_ROUTES, INTERNAL_V1_ROUTES, extract_heredoc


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


if __name__ == "__main__":
    unittest.main()
