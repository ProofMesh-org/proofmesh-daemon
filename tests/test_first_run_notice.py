"""Check the one-time Host token notice, its console address, and Compose passthrough.

Two layers are exercised:

* ``host/bootstrap.py`` directly — a fresh state directory must print the token
  on a line of its own exactly once, together with the save-now hint, the console
  address and the member-token management guidance, and must never
  claim that the console issues verifier tokens; a second run must be completely
  silent;
* the real entrypoint with a Compose-rendered ``host`` environment — the console
  address must follow ``PROOFMESH_PUBLIC_URL`` → ``PROOFMESH_ORIGIN`` →
  ``PROOFMESH_BIND`` + ``PROOFMESH_PORT`` and fall back to
  ``docker compose port web 8080`` when Docker picks a range or ephemeral port.

``python tests/test_first_run_notice.py`` and ``pytest -q`` both work; the
Compose-rendered cases are skipped only when ``docker compose`` is unavailable.
"""

import hashlib
import json
import os
from pathlib import Path
import select
import shutil
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[1]
BOOTSTRAP = ROOT / "host/bootstrap.py"
ENTRYPOINT = ROOT / "host/entrypoint.sh"

# A clean base environment: the caller's PROOFMESH_* / POSTGRES_* / COMPOSE_*
# variables must not leak into the derivation under test.
BASE_ENV = {
    key: value
    for key, value in os.environ.items()
    if not key.startswith(("PROOFMESH_", "POSTGRES_", "COMPOSE_"))
    and key != "BASH_ENV"
}


def _compose_command():
    explicit = os.getenv("DOCKER_COMPOSE")
    if explicit:
        return [explicit]
    docker = shutil.which("docker")
    if not docker:
        return None
    return [docker, "compose"]


COMPOSE = _compose_command()


def run_bootstrap(state, env=None, *args):
    """Run the real bootstrap with a clean environment plus ``env``."""
    return subprocess.run(
        [sys.executable, str(BOOTSTRAP), "--state-dir", str(state), *args],
        env={**BASE_ENV, "PYTHONUTF8": "1", **(env or {})},
        check=True, capture_output=True, encoding="utf-8", timeout=30,
    )


class BootstrapNoticeTests(unittest.TestCase):
    """The token notice, produced by bootstrap itself."""

    def setUp(self):
        directory = TemporaryDirectory(prefix="pm-first-run-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def state_dir(self, name):
        return self.root / name

    def test_first_run_prints_token_once_with_console_address(self):
        state = self.state_dir("state")
        result = run_bootstrap(state, {"PROOFMESH_BIND": "127.0.0.1",
                                       "PROOFMESH_PORT": "8181"})
        token = (state / "host.token").read_text(encoding="utf-8").strip()

        # The token appears exactly once, on a line of its own.
        self.assertFalse(result.stdout)
        self.assertEqual(result.stderr.count(token), 1)
        self.assertEqual(result.stderr.splitlines().count(token), 1)
        # ... together with the save-now hint, the console address and the next step.
        self.assertTrue("请立即保存，之后不会再次显示" in result.stderr)
        self.assertTrue("控制台地址：http://127.0.0.1:8181/admin" in result.stderr)
        self.assertTrue("admin-control" in result.stderr)
        self.assertTrue("管理已有成员令牌" in result.stderr)
        self.assertFalse("发放成员令牌" in result.stderr)
        # The Client installer handles verifier credentials separately.
        self.assertFalse("verifier 令牌" in result.stderr)

        # One artefact only, with the modes the credential model promises.
        self.assertEqual(sorted(path.name for path in state.iterdir()), ["host.token"])
        self.assertEqual(state.stat().st_mode & 0o777, 0o700)
        self.assertEqual((state / "host.token").stat().st_mode & 0o777, 0o600)

    def test_second_run_is_silent_and_keeps_the_token(self):
        state = self.state_dir("rerun")
        run_bootstrap(state, {"PROOFMESH_PORT": "8181"})
        digest = hashlib.sha256((state / "host.token").read_bytes()).hexdigest()

        again = run_bootstrap(state, {"PROOFMESH_PORT": "8181"})
        self.assertFalse(again.stdout)
        self.assertFalse(again.stderr)
        self.assertEqual(
            hashlib.sha256((state / "host.token").read_bytes()).hexdigest(), digest)
        self.assertEqual(sorted(path.name for path in state.iterdir()), ["host.token"])

    def test_existing_token_mode_is_retightened_without_printing(self):
        state = self.state_dir("modes")
        run_bootstrap(state)
        token_path = state / "host.token"
        token_path.chmod(0o644)

        again = run_bootstrap(state)
        self.assertEqual(token_path.stat().st_mode & 0o777, 0o600)
        self.assertFalse(again.stderr)

    def test_console_address_from_environment(self):
        # Every derivation case from the Compose-hosted notice, without rendering
        # Compose: PUBLIC_URL first, then ORIGIN, then BIND + PORT.
        cases = (
            ({}, "http://127.0.0.1:8788/admin"),
            ({"PROOFMESH_PORT": "8181"}, "http://127.0.0.1:8181/admin"),
            ({"PROOFMESH_BIND": "192.0.2.8", "PROOFMESH_PORT": "8181"},
             "http://192.0.2.8:8181/admin"),
            ({"PROOFMESH_BIND": "0.0.0.0", "PROOFMESH_PORT": "8080"},
             "http://127.0.0.1:8080/admin"),
            ({"PROOFMESH_BIND": "[::1]", "PROOFMESH_PORT": "8080"},
             "http://[::1]:8080/admin"),
            ({"PROOFMESH_BIND": "::", "PROOFMESH_PORT": "8080"},
             "http://[::1]:8080/admin"),
            ({"PROOFMESH_BIND": "fe80::1", "PROOFMESH_PORT": "8080"},
             "http://[fe80::1]:8080/admin"),
            ({"PROOFMESH_ORIGIN": "https://mesh.example:8443/",
              "PROOFMESH_PORT": "8181"}, "https://mesh.example:8443/admin"),
            ({"PROOFMESH_ORIGIN": "https://mesh.example",
              "PROOFMESH_PUBLIC_URL": "https://ops.example/panel/"},
             "https://ops.example/panel/admin"),
        )
        for index, (overrides, expected) in enumerate(cases):
            with self.subTest(overrides=overrides):
                state = self.state_dir(f"env-{index}")
                stderr = run_bootstrap(state, overrides).stderr
                self.assertTrue("控制台地址：" + expected in stderr)
                token = (state / "host.token").read_text(encoding="utf-8").strip()
                self.assertEqual(stderr.count(token), 1)

    def test_unresolved_port_points_at_compose_port(self):
        for index, port in enumerate(("0", "8181-8182")):
            with self.subTest(port=port):
                state = self.state_dir(f"port-{index}")
                stderr = run_bootstrap(state, {"PROOFMESH_PORT": port}).stderr
                self.assertTrue("docker compose port web 8080" in stderr)
                self.assertFalse("控制台地址：http" in stderr)

    def test_base_url_override_wins_over_the_environment(self):
        state = self.state_dir("override")
        result = run_bootstrap(
            state,
            {"PROOFMESH_PUBLIC_URL": "https://legacy.example",
             "PROOFMESH_ORIGIN": "https://origin.example"},
            "--base-url", "https://explicit.example/panel/",
        )
        self.assertTrue("控制台地址：https://explicit.example/panel/admin" in result.stderr)
        self.assertFalse("legacy.example" in result.stderr)
        self.assertFalse("origin.example" in result.stderr)


class EntrypointFixture(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="pm-compose-notice-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.env_file = self.root / "compose.env"
        self.env_file.write_text(
            "POSTGRES_PASSWORD=fixture\n"
            "PROOFMESH_HOST_IMAGE=example.invalid/daemon-host:ci\n"
            "PROOFMESH_WEB_IMAGE=example.invalid/daemon-web:ci\n",
            encoding="utf-8",
        )
        self.env = {
            **BASE_ENV,
            "PATH": str(self.root) + os.pathsep + os.environ.get("PATH", ""),
            "PYTHONUTF8": "1",
            "TEST_PYTHON": sys.executable,
            "TEST_START": str(ROOT / "host/start.py"),
        }
        # Native migration is stubbed; credential bootstrap remains real.
        self.stub("python", """
case "$1" in
    /opt/proofmesh/host/start.py) shift; exec "$TEST_PYTHON" "$TEST_START" "$@" ;;
    *) exit 1 ;;
esac
""")
        self.stub("pm-host", """
set -eu
if [[ $# == 1 && $1 == --migrate ]]; then
    echo migrate >> "$TEST_CALLS"
    if [[ ! -e "$TEST_CALLS.once" ]]; then
        touch "$TEST_CALLS.once"
        exit "${TEST_STATUS:-0}"
    fi
    exit "${TEST_RETRY_STATUS:-0}"
fi
echo serve >> "$TEST_CALLS"
[[ $# == 0 && -n "$PROOFMESH_RUST_HOST_TOKEN" ]]
[[ "$PROOFMESH_RUST_HOST_TOKEN" == "$(< "$PROOFMESH_STATE_DIR/host.token")" ]]
""")
        self.calls = self.root / "calls"
        self.env["TEST_CALLS"] = str(self.calls)
        self.host = {"PROOFMESH_DATABASE_URL": "postgresql://fixture.invalid/test"}

    def stub(self, name, body):
        path = self.root / name
        path.write_text("#!/usr/bin/env bash\n" + body, encoding="utf-8", newline="\n")
        path.chmod(0o755)

    def run_entrypoint(self, host_env, state):
        return subprocess.run(
            ["bash", str(ENTRYPOINT)],
            env={**self.env, **host_env, "PROOFMESH_STATE_DIR": str(state)},
            check=True, capture_output=True, encoding="utf-8", timeout=60,
        )


class EntrypointTests(EntrypointFixture):
    def test_missing_database_or_bad_state_stops_before_migration(self):
        outside = self.root / "outside"
        outside.mkdir(mode=0o755)
        link = self.root / "alias"
        link.symlink_to(outside)
        for url in (None, "", "  "):
            env = {} if url is None else {"PROOFMESH_DATABASE_URL": url}
            with self.subTest(url=url), self.assertRaises(subprocess.CalledProcessError):
                self.run_entrypoint(env, self.root / "state")
        for state in ("", ".", "/", "relative", outside / "..", link, link / "child", self.env_file):
            with self.subTest(state=state), self.assertRaises(subprocess.CalledProcessError):
                self.run_entrypoint(self.host, state)
        self.assertFalse(self.calls.exists())
        self.assertFalse(list(outside.iterdir()))

    def install_signal_fixture(self):
        self.stub("pm-host", """
set -eu
if [[ ${1:-} == --migrate ]]; then
    [[ -z ${PROOFMESH_RUST_HOST_TOKEN:-} ]]
    [[ $BLOCK != serve ]] || exit 0
else
    [[ $BLOCK == serve && -n $PROOFMESH_RUST_HOST_TOKEN ]]
fi
exec "$TEST_PYTHON" - <<'PYTHON'
import os, signal
# The exit status acknowledges TERM. Avoid re-entering buffered stdout if
# the signal arrives before the readiness write has fully returned.
signal.signal(signal.SIGTERM, lambda *args: os._exit(42))
signal.alarm(20)
print(os.getpid(), flush=True)
signal.pause()
PYTHON
""")

    def test_sigterm_during_spawn_and_wait_is_acknowledged_and_reaped(self):
        self.install_signal_fixture()
        # Hold Popen open after the child installs its handler. Inject a real
        # TERM before the constructor returns, or inside the first wait call.
        self.stub("python", """
cd "$(dirname "$TEST_START")"
exec "$TEST_PYTHON" - <<'PYTHON'
import os, signal, subprocess, sys
import start

class SynchronizedChild(subprocess.Popen):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, stdout=subprocess.PIPE, **kwargs)
        global child
        child = self
        if int(self.stdout.readline()) != self.pid:
            sys.exit("migration failed to signal readiness")
        if os.environ["BLOCK"] == "spawn":
            os.kill(os.getpid(), signal.SIGTERM)

    def wait(self, *args, **kwargs):
        if os.environ["BLOCK"] == "wait" and not getattr(self, "sent", False):
            self.sent = True
            os.kill(os.getpid(), signal.SIGTERM)
        return super().wait(*args, **kwargs)

subprocess.Popen = SynchronizedChild
try:
    start.main()
finally:
    # Check that the launcher itself collected the acknowledgement exit code.
    if child.returncode != 42:
        child.kill()
        child.wait()
        sys.exit("migration did not acknowledge SIGTERM and get reaped")
PYTHON
""")
        state = self.root / "private state"
        for phase in ("spawn", "wait"):
            env = {**self.host, "PROOFMESH_RUST_HOST_TOKEN": "ignored", "BLOCK": phase}
            with self.subTest(phase=phase):
                with self.assertRaises(subprocess.CalledProcessError) as error:
                    self.run_entrypoint(env, state)
                self.assertEqual(error.exception.returncode, 143)
                self.assertFalse((state / "host.token").exists())

    def test_sigterm_reaches_exec_server(self):
        self.install_signal_fixture()
        state = self.root / "private state"
        env = {**self.env, **self.host, "PROOFMESH_STATE_DIR": str(state), "BLOCK": "serve"}
        with subprocess.Popen(["bash", str(ENTRYPOINT)], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, env=env, start_new_session=True) as proc:
            try:
                self.assertTrue(select.select([proc.stdout], [], [], 15)[0])
                self.assertEqual(int(proc.stdout.readline()), proc.pid)
                proc.terminate()
                proc.communicate(timeout=15)
                self.assertEqual(proc.returncode, 42)
                self.assertTrue((state / "host.token").exists())
            finally:
                if proc.poll() is None:
                    os.killpg(proc.pid, signal.SIGKILL)

    def test_restart_keeps_credential_out_of_traces(self):
        state = self.root / "private state"
        first = self.run_entrypoint(self.host, state)
        token = (state / "host.token").read_text().strip()
        self.assertEqual((first.stderr + first.stdout).count(token), 1)
        again = subprocess.run(
            ["bash", "-x", str(ENTRYPOINT)], check=True, capture_output=True, text=True,
            env={**self.env, **self.host, "PROOFMESH_STATE_DIR": str(state)}, timeout=10,
        )
        self.assertFalse(token in again.stdout + again.stderr)
        self.assertFalse(self.host["PROOFMESH_DATABASE_URL"] in again.stdout + again.stderr)
        self.assertTrue(token == (state / "host.token").read_text().strip(), "token changed")
        self.assertEqual(self.calls.read_text().splitlines(), ["migrate", "serve"] * 2)

    def test_connection_failure_retries_before_bootstrap(self):
        host = {**self.host, "TEST_STATUS": "3", "PROOFMESH_DB_WAIT_SECONDS": "08.5"}
        result = self.run_entrypoint(host, self.root / "state")
        self.assertEqual(self.calls.read_text().splitlines(), ["migrate", "migrate", "serve"])
        self.assertFalse(host["PROOFMESH_DATABASE_URL"] in result.stderr + result.stdout)

    def test_permanent_error_and_connection_timeout_stop_before_bootstrap(self):
        for status, wait in ((1, "10"), (2, "10"), (42, "10"), (3, "0"), (3, ".05")):
            with self.subTest(status=status, wait=wait):
                self.calls.write_text("")
                self.calls.with_suffix(".once").unlink(missing_ok=True)
                host = {**self.host, "TEST_STATUS": str(status), "PROOFMESH_DB_WAIT_SECONDS": wait}
                state = self.root / "failed-state"
                with self.assertRaises(subprocess.CalledProcessError) as result:
                    self.run_entrypoint(host, state)
                self.assertEqual(result.exception.returncode, status)
                self.assertEqual(self.calls.read_text().splitlines(), ["migrate"])
                self.assertFalse((state / "host.token").exists())

    def test_invalid_token_is_not_echoed_by_bootstrap_or_entrypoint(self):
        state = self.root / "state"
        state.mkdir(mode=0o700)
        token = state / "host.token"
        marker = "synthetic-private-marker"
        for index, suffix in enumerate((b" ", b"\nsecond", b"\x00", b"\xff"), 1):
            token.write_bytes(marker.encode() + suffix)
            token.chmod(0o600)
            for command in ("bootstrap", "entrypoint"):
                with self.subTest(command=command, suffix=suffix):
                    with self.assertRaises(subprocess.CalledProcessError) as failure:
                        if command == "bootstrap":
                            run_bootstrap(state)
                        else:
                            self.run_entrypoint(self.host, state)
                    error = failure.exception
                    self.assertFalse(marker in error.stdout + error.stderr, "invalid token echoed")
            self.assertEqual(self.calls.read_text().splitlines(), ["migrate"] * index)

    def test_invalid_wait_fails_before_migration(self):
        for wait in ("-1", "nan", "inf", "SECONDS+10"):
            with self.subTest(wait=wait), self.assertRaises(subprocess.CalledProcessError):
                self.run_entrypoint({**self.host, "PROOFMESH_DB_WAIT_SECONDS": wait},
                                    self.root / "state")
            self.assertFalse(self.calls.exists())

    def test_unsafe_token_reread_fails_on_first_start_and_rebuild(self):
        # Change permissions after bootstrap, before the final validated read.
        self.stub("python", """
cd "$(dirname "$TEST_START")"
exec "$TEST_PYTHON" - <<'PYTHON'
import start
def corrupt(state):
    (state / "host.token").chmod(0o644)
    return start.read_original(state)
start.read_original = start.read_host_token
start.read_host_token = corrupt
start.main()
PYTHON
""")
        state = self.root / "entrypoint-state"
        for attempt in (1, 2):
            with self.assertRaises(subprocess.CalledProcessError) as result:
                self.run_entrypoint(self.host, state)
            token = (state / "host.token").read_text().strip()
            self.assertEqual(result.exception.stderr.count(token), 2 - attempt)
            self.assertFalse("starting pm-host" in result.exception.stderr)
            self.assertEqual(self.calls.read_text().splitlines(), ["migrate"] * attempt)


@unittest.skipUnless(COMPOSE, "docker compose is required to render the server stack")
class ComposeRenderedNoticeTests(EntrypointFixture):
    """The same notice driven by the environment Compose renders for ``host``."""

    def render(self, overrides):
        result = subprocess.run(
            [*COMPOSE, "--env-file", str(self.env_file), "config", "--format", "json"],
            cwd=ROOT, env={**self.env, **overrides}, check=True,
            capture_output=True, encoding="utf-8", timeout=60,
        )
        return json.loads(result.stdout)

    def host_environment(self, overrides):
        return self.render(overrides)["services"]["host"]["environment"]

    def test_compose_passes_the_console_environment_to_host(self):
        host = self.host_environment({
            "PROOFMESH_ORIGIN": "https://mesh.example",
            "PROOFMESH_PUBLIC_URL": "https://ops.example/panel/",
            "PROOFMESH_BIND": "0.0.0.0",
            "PROOFMESH_PORT": "8181",
        })
        self.assertEqual(host["PROOFMESH_ORIGIN"], "https://mesh.example")
        self.assertEqual(host["PROOFMESH_PUBLIC_URL"], "https://ops.example/panel/")
        self.assertEqual(host["PROOFMESH_BIND"], "0.0.0.0")
        self.assertEqual(host["PROOFMESH_PORT"], "8181")

    def test_compose_derived_console_address(self):
        fixtures = (
            ({}, "http://127.0.0.1:8080/admin"),
            ({"PROOFMESH_PORT": "8181"}, "http://127.0.0.1:8181/admin"),
            ({"PROOFMESH_BIND": "192.0.2.8", "PROOFMESH_PORT": "8181"},
             "http://192.0.2.8:8181/admin"),
            ({"PROOFMESH_BIND": "0.0.0.0"}, "http://127.0.0.1:8080/admin"),
            ({"PROOFMESH_BIND": "[::1]"}, "http://[::1]:8080/admin"),
            ({"PROOFMESH_BIND": "::"}, "http://[::1]:8080/admin"),
            ({"PROOFMESH_ORIGIN": "https://mesh.example:8443/", "PROOFMESH_PORT": "8181"},
             "https://mesh.example:8443/admin"),
            ({"PROOFMESH_ORIGIN": "https://mesh.example",
              "PROOFMESH_PUBLIC_URL": "https://ops.example/panel/"},
             "https://ops.example/panel/admin"),
            ({"PROOFMESH_PORT": "0"}, "docker compose port web 8080"),
            ({"PROOFMESH_PORT": "8181-8182"}, "docker compose port web 8080"),
        )
        for index, (overrides, expected) in enumerate(fixtures):
            with self.subTest(overrides=overrides):
                host = self.host_environment(overrides)
                self.assertEqual(host["PROOFMESH_ORIGIN"],
                                 overrides.get("PROOFMESH_ORIGIN", ""))
                state = self.root / f"compose-{index}"
                stderr = self.run_entrypoint(host, state).stderr
                if expected.startswith("docker compose"):
                    self.assertTrue(expected in stderr)
                    self.assertFalse("控制台地址：http" in stderr)
                else:
                    self.assertTrue("控制台地址：" + expected in stderr)

    def test_compose_defaults_and_overrides_for_native_host(self):
        defaults = self.host_environment({})
        self.assertEqual(defaults["PROOFMESH_DB_WAIT_SECONDS"], "60")
        self.assertEqual(defaults["PROOFMESH_RUST_CLIENT_ARTIFACTS"], "false")
        overrides = {"PROOFMESH_DB_WAIT_SECONDS": "12.5",
                     "PROOFMESH_RUST_CLIENT_ARTIFACTS": "true"}
        configured = self.host_environment(overrides)
        for key, value in overrides.items():
            self.assertEqual(configured[key], value)

    def test_admin_routes_require_explicit_opt_in(self):
        key = "PROOFMESH_CAPABILITIES"
        env = self.host_environment({})
        self.assertNotIn("PROOFMESH_RUST_ROUTES", env)
        self.assertNotIn("PROOFMESH_CLIENT_ARTIFACTS_DIR", env)
        defaults = [cap.strip() for cap in env[key].split(",")]
        self.assertEqual(defaults, ["core"])
        self.assertTrue({"admin", "admin-control"}.isdisjoint(defaults))
        capabilities = ",".join([*defaults, "admin-control"])
        self.assertEqual(self.host_environment({key: capabilities})[key], capabilities)

    def test_capability_allowlist_upgrade(self):
        legacy = "PROOFMESH_RUST_ROUTES"
        key = "PROOFMESH_CAPABILITIES"
        for overrides, expected in (
            ({legacy: "health"}, "core"),
            ({legacy: "health", key: ""}, "core"),
            ({legacy: "health,admin-control"}, "core"),
            ({legacy: "health,admin-control", key: "health"}, "health"),
        ):
            with self.subTest(overrides=overrides):
                host = self.host_environment(overrides)
                self.assertNotIn(legacy, host)
                self.assertEqual(host[key], expected)

    def test_external_database_url_reaches_host_only(self):
        url = "postgresql://example.invalid/proofmesh"
        services = self.render({"PROOFMESH_DATABASE_URL": url})["services"]
        self.assertEqual(services["host"]["environment"]["PROOFMESH_DATABASE_URL"], url)
        for name in ("web", "db"):
            self.assertNotIn("PROOFMESH_DATABASE_URL", services[name]["environment"])

    def test_entrypoint_prints_token_once_and_stays_silent(self):
        host = self.host_environment({})
        state = self.root / "entrypoint-state"

        first = self.run_entrypoint(host, state)
        token = (state / "host.token").read_text(encoding="utf-8").strip()
        self.assertEqual(first.stderr.count(token), 1)
        self.assertTrue("控制台地址：http://127.0.0.1:8080/admin" in first.stderr)
        self.assertTrue("请立即保存" in first.stderr)
        self.assertEqual(sorted(path.name for path in state.iterdir()), ["host.token"])
        self.assertEqual((state / "host.token").stat().st_mode & 0o777, 0o600)

        second = self.run_entrypoint(host, state)
        self.assertFalse(token in second.stderr + second.stdout)
        self.assertFalse("请立即保存" in second.stderr)
        self.assertFalse("控制台地址" in second.stderr)


if __name__ == "__main__":
    unittest.main()
