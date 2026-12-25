"""Credential-leak regression tests for the real probe, bootstrap and entrypoint.

These tests protect negative properties that are easy to lose while every
positive test keeps passing:

* the real ``host/healthcheck.py`` writes nothing to stdout or stderr on success
  and on every failure path, so a token can never reach
  ``docker inspect``/``.State.Health.Log`` through health-check output;
* validation failures in ``host/bootstrap.py`` never echo the contents of an
  invalid ``host.token`` (directly, through ``main()``, through the CLI, or
  through ``host/entrypoint.sh``, whose stderr becomes the container log).

Only fake markers are used; no value here is a credential. The tests are
stdlib-only and work on Python 3.11+.

``python tests/test_credential_leak_paths.py`` and ``pytest -q`` both work.
"""

import http.client
from http.server import BaseHTTPRequestHandler, HTTPServer
import importlib.util
import io
from contextlib import redirect_stderr, redirect_stdout
import os
from pathlib import Path
import runpy
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]
PROBE = ROOT / "host/healthcheck.py"
BOOTSTRAP_PATH = ROOT / "host/bootstrap.py"
ENTRYPOINT = ROOT / "host/entrypoint.sh"

# Recognisable fake values. They are deliberately not shaped like credentials.
SECRET_MARKER = "FAKE-SECRET-LEAK-MARKER-0123456789"
HEALTH_MARKER = "FAKE-HEALTH-LEAK-MARKER-9876543210"

# The caller's PROOFMESH_* / POSTGRES_* / COMPOSE_* variables must not affect
# the processes started here.
BASE_ENV = {
    key: value
    for key, value in os.environ.items()
    if not key.startswith(("PROOFMESH_", "POSTGRES_", "COMPOSE_"))
}


def _load_bootstrap():
    spec = importlib.util.spec_from_file_location("bootstrap_under_leak_test", BOOTSTRAP_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


BOOTSTRAP = _load_bootstrap()


def invalid_token_files():
    """(label, on-disk bytes) for token files a valid bootstrap must reject.

    Every non-blank case embeds the fake marker, so a message that echoes the
    content (or even ``repr`` of it) is caught by the marker assertions.
    """
    return (
        ("blank", b" \t\n"),
        ("multi-line", f"{SECRET_MARKER}\n{SECRET_MARKER}-second\n".encode("utf-8")),
        ("nul", f"{SECRET_MARKER}\x00".encode("utf-8")),
        ("carriage-return", f"{SECRET_MARKER}\r\n".encode("utf-8")),
        ("non-utf8", b"\xff" + SECRET_MARKER.encode("ascii") + b"\xfe"),
    )


class _LoopbackProbeServer:
    """A minimal authenticated ``/api/health`` endpoint on a loopback port."""

    def __init__(self):
        self.status = 200
        self.requests = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                owner.requests.append((self.path, self.headers.get("Authorization")))
                self.send_response(owner.status)
                if owner.status in (301, 302):
                    self.send_header("Location", "/redirected")
                self.end_headers()

            def log_message(self, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc_info):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    @property
    def address(self):
        return self.server.server_address


class HealthcheckSilenceTests(unittest.TestCase):
    """The real health probe must stay silent on every path."""

    def setUp(self):
        directory = TemporaryDirectory(prefix="pm-healthcheck-leak-")
        self.addCleanup(directory.cleanup)
        self.state = Path(directory.name)
        (self.state / "host.token").write_text(HEALTH_MARKER + "\n", encoding="utf-8")

    def run_probe(self):
        env = {
            "PROOFMESH_STATE_DIR": str(self.state),
            # If the probe ever goes through a proxy instead of loopback, make
            # that visible as a failure rather than a silent pass.
            "http_proxy": "http://127.0.0.1:1",
            "HTTP_PROXY": "http://127.0.0.1:1",
            "no_proxy": "",
        }
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, env), redirect_stdout(stdout), redirect_stderr(stderr):
            result = runpy.run_path(str(PROBE))["main"]()
        return result, stdout.getvalue(), stderr.getvalue()

    def assert_silent(self, result, stdout, stderr, expected):
        self.assertEqual(result, expected)
        self.assertEqual(stdout, "", "healthcheck wrote to stdout")
        self.assertEqual(stderr, "", "healthcheck wrote to stderr")
        self.assertNotIn(HEALTH_MARKER, stdout + stderr)

    def test_success_and_failure_statuses_write_nothing(self):
        with _LoopbackProbeServer() as server:
            connection = http.client.HTTPConnection
            for status in (200, 204, 301, 302, 400, 401, 403, 404, 500, 503):
                with self.subTest(status=status):
                    server.status = status
                    server.requests.clear()
                    with patch(
                        "http.client.HTTPConnection",
                        return_value=connection(*server.address, timeout=4),
                    ) as connect:
                        result, stdout, stderr = self.run_probe()
                    connect.assert_called_once_with("127.0.0.1", 8788, timeout=4)
                    self.assert_silent(result, stdout, stderr, int(status != 200))
                    self.assertEqual(
                        server.requests,
                        [("/api/health", "Bearer " + HEALTH_MARKER)],
                    )

    def test_connection_and_protocol_errors_write_nothing(self):
        class FailingConnection:
            """Raises from request(), where a real connection failure surfaces."""

            def __init__(self, error):
                self.error = error
                self.closed = False

            def request(self, *args, **kwargs):
                raise self.error

            def getresponse(self):
                raise self.error

            def close(self):
                self.closed = True

        for error in (
            ConnectionRefusedError("refused"),
            OSError(111, "connection refused"),
            http.client.BadStatusLine("not http"),
            http.client.HTTPException("protocol error"),
            ValueError("bad response"),
        ):
            with self.subTest(error=type(error).__name__):
                connection = FailingConnection(error)
                with patch("http.client.HTTPConnection", return_value=connection):
                    result, stdout, stderr = self.run_probe()
                self.assertTrue(connection.closed, "probe must close its connection")
                self.assert_silent(result, stdout, stderr, 1)

    def test_missing_blank_or_invalid_token_writes_nothing_and_never_requests(self):
        token_path = self.state / "host.token"
        cases = (
            ("missing", None),
            ("empty", b""),
            ("blank", b" \t\n"),
            ("invalid-utf8", b"\xff" + HEALTH_MARKER.encode("ascii") + b"\xfe"),
        )
        for label, content in cases:
            with self.subTest(case=label):
                token_path.unlink(missing_ok=True)
                if content is not None:
                    token_path.write_bytes(content)
                with patch("http.client.HTTPConnection") as connect:
                    result, stdout, stderr = self.run_probe()
                connect.return_value.request.assert_not_called()
                self.assert_silent(result, stdout, stderr, 1)

    def test_cli_process_is_silent_for_unusable_tokens(self):
        token_path = self.state / "host.token"
        for label, content in (
            ("missing", None),
            ("blank", b" \n"),
            ("invalid-utf8", b"\xff" + HEALTH_MARKER.encode("ascii")),
        ):
            with self.subTest(case=label):
                token_path.unlink(missing_ok=True)
                if content is not None:
                    token_path.write_bytes(content)
                result = subprocess.run(
                    [sys.executable, str(PROBE)],
                    env={**BASE_ENV, "PROOFMESH_STATE_DIR": str(self.state), "PYTHONUTF8": "1"},
                    capture_output=True, timeout=30,
                )
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, b"", "healthcheck CLI wrote to stdout")
                self.assertEqual(result.stderr, b"", "healthcheck CLI wrote to stderr")
                self.assertNotIn(HEALTH_MARKER.encode("ascii"), result.stdout + result.stderr)


class BootstrapErrorSilenceTests(unittest.TestCase):
    """Invalid token files are rejected without echoing their contents."""

    def setUp(self):
        directory = TemporaryDirectory(prefix="pm-bootstrap-leak-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.state = self.root / "state"
        self.state.mkdir(mode=0o700)
        self.token = self.state / "host.token"

    def write_invalid(self, data):
        self.token.write_bytes(data)
        self.token.chmod(0o644)

    def assert_no_marker(self, text, label):
        self.assertNotIn(SECRET_MARKER, text)
        if label == "blank":
            # A message that interpolates the raw text or ``repr(text)`` would
            # carry the escaped tab. The static messages never need to.
            self.assertNotIn("\\t", text)
            self.assertNotIn("\\x09", text)

    def assert_unchanged(self, data):
        self.assertEqual(self.token.read_bytes(), data)
        self.assertEqual(stat.S_IMODE(self.token.stat().st_mode), 0o644)

    def test_direct_validation_errors_do_not_echo_the_file(self):
        for label, data in invalid_token_files():
            with self.subTest(case=label):
                self.write_invalid(data)
                with self.assertRaises(ValueError) as caught:
                    BOOTSTRAP.ensure_host_token(self.state)
                self.assert_no_marker(str(caught.exception), label)
                self.assert_no_marker(repr(caught.exception), label)
                self.assert_unchanged(data)

    def test_bootstrap_main_reports_nothing_to_stdout_or_stderr(self):
        for label, data in invalid_token_files():
            with self.subTest(case=label):
                self.write_invalid(data)
                stdout, stderr = io.StringIO(), io.StringIO()
                result = None
                error = None
                with redirect_stdout(stdout), redirect_stderr(stderr):
                    try:
                        result = BOOTSTRAP.main(["--state-dir", str(self.state)])
                    except (SystemExit, Exception) as exc:  # validation errors or exit()
                        error = exc
                output = stdout.getvalue() + stderr.getvalue()
                self.assert_no_marker(output, label)
                if error is not None:
                    self.assert_no_marker(str(error), label)
                    self.assert_no_marker(repr(error), label)
                    if isinstance(error, SystemExit):
                        self.assertNotIn(error.code, (None, 0))
                else:
                    self.assertNotEqual(result, 0, "invalid host.token must fail bootstrap")
                self.assert_unchanged(data)

    def test_bootstrap_cli_stderr_does_not_leak_the_file(self):
        marker = SECRET_MARKER.encode("ascii")
        for label, data in invalid_token_files():
            with self.subTest(case=label):
                self.write_invalid(data)
                result = subprocess.run(
                    [sys.executable, str(BOOTSTRAP_PATH), "--state-dir", str(self.state)],
                    env={**BASE_ENV, "PYTHONUTF8": "1"},
                    capture_output=True, timeout=30,
                )
                output = result.stdout + result.stderr
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, b"", "bootstrap CLI wrote to stdout")
                self.assertNotIn(marker, output)
                if label == "blank":
                    self.assertNotIn(b"\\t", output)
                    self.assertNotIn(b"\\x09", output)
                self.assertIn(b"ValueError", result.stderr)
                self.assert_unchanged(data)


class EntrypointFailureLeakTests(unittest.TestCase):
    """The entrypoint's stderr (the container log) must not echo a bad token."""

    def setUp(self):
        directory = TemporaryDirectory(prefix="pm-entrypoint-leak-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.env = {
            **BASE_ENV,
            "PATH": str(self.bin) + os.pathsep + os.environ.get("PATH", ""),
            "PYTHONUTF8": "1",
            "TEST_PYTHON": sys.executable,
            "TEST_BOOTSTRAP": str(BOOTSTRAP_PATH),
        }
        # Migration is stubbed as in test_first_run_notice.py; bootstrap is real.
        self.stub("python", """
case "$1" in
    -) exec "$TEST_PYTHON" - ;;
    /opt/proofmesh/host/bootstrap.py) shift; exec "$TEST_PYTHON" "$TEST_BOOTSTRAP" "$@" ;;
    *) exit 1 ;;
esac
""")
        self.stub("pm-host", """
set -eu
if [[ $# == 1 && $1 == --migrate ]]; then
    echo migrate >> "$TEST_CALLS"
    exit 0
fi
echo serve >> "$TEST_CALLS"
""")

    def stub(self, name, body):
        path = self.bin / name
        path.write_text("#!/usr/bin/env bash\n" + body, encoding="utf-8", newline="\n")
        path.chmod(0o755)

    def test_entrypoint_failure_keeps_invalid_token_out_of_its_logs(self):
        marker = SECRET_MARKER.encode("ascii")
        for label, data in invalid_token_files():
            with self.subTest(case=label):
                state = self.root / f"state-{label}"
                state.mkdir(mode=0o700)
                token = state / "host.token"
                token.write_bytes(data)
                token.chmod(0o644)
                calls = self.root / f"calls-{label}"
                result = subprocess.run(
                    ["bash", str(ENTRYPOINT)],
                    env={
                        **self.env,
                        "TEST_CALLS": str(calls),
                        "PROOFMESH_DATABASE_URL": "postgresql://fixture.invalid/test",
                        "PROOFMESH_STATE_DIR": str(state),
                    },
                    capture_output=True, timeout=60,
                )
                output = result.stdout + result.stderr
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn(marker, output)
                self.assertNotIn(b"==> starting pm-host", output)
                if label == "blank":
                    self.assertNotIn(b"\\t", output)
                self.assertEqual(calls.read_text(encoding="utf-8").splitlines(), ["migrate"])
                self.assertEqual(token.read_bytes(), data)
                self.assertEqual(stat.S_IMODE(token.stat().st_mode), 0o644)


if __name__ == "__main__":
    unittest.main()
