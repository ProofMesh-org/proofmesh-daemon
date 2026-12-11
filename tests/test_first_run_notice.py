"""Check the first-run notice using the Compose-rendered Host environment."""

import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[1]


class FirstRunNoticeTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="pm-first-run-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.env_file = self.root / "compose.env"
        self.env_file.write_text(
            "POSTGRES_PASSWORD=fixture\n"
            "PROOFMESH_HOST_IMAGE=example.invalid/daemon-host:ci\n"
            "PROOFMESH_VERIFIER_IMAGE=example.invalid/verifier:ci\n",
            encoding="utf-8",
        )
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith(("PROOFMESH_", "POSTGRES_", "COMPOSE_"))}
        self.env.update(
            PATH=str(self.root) + os.pathsep + self.env["PATH"],
            PYTHONUTF8="1",
            TEST_PYTHON=sys.executable,
            TEST_BOOTSTRAP=str(ROOT / "host/bootstrap.py"),
        )
        # Run the real entrypoint and bootstrap without starting a database or pm-host.
        self.stub("python", """
case "$1" in
    -) cat >/dev/null ;;
    -m) [[ "$2" == proofmesh.cli && "$3" == db-init ]] ;;
    /opt/proofmesh/host/bootstrap.py) shift; exec "$TEST_PYTHON" "$TEST_BOOTSTRAP" "$@" ;;
    *) exit 1 ;;
esac
""")
        self.stub("pm-host", "exit 0\n")

    def stub(self, name, body):
        path = self.root / name
        path.write_text("#!/usr/bin/env bash\n" + body, encoding="utf-8", newline="\n")
        path.chmod(0o755)

    def notice(self, env):
        with TemporaryDirectory(dir=self.root, prefix="state-") as state:
            result = subprocess.run(
                ["bash", str(ROOT / "host/entrypoint.sh")],
                env={**self.env, **env, "PROOFMESH_STATE_DIR": state},
                check=True, capture_output=True, encoding="utf-8", timeout=30,
            )
            return result.stderr

    def test_compose_notice(self):
        fixtures = (
            ({}, "打开 http://127.0.0.1:8080/admin"),
            ({"PROOFMESH_PORT": "8181"}, "打开 http://127.0.0.1:8181/admin"),
            ({"PROOFMESH_BIND": "192.0.2.8", "PROOFMESH_PORT": "8181"}, "打开 http://192.0.2.8:8181/admin"),
            ({"PROOFMESH_BIND": "0.0.0.0"}, "打开 http://127.0.0.1:8080/admin"),
            ({"PROOFMESH_BIND": "[::1]"}, "打开 http://[::1]:8080/admin"),
            ({"PROOFMESH_BIND": "::"}, "打开 http://[::1]:8080/admin"),
            ({"PROOFMESH_ORIGIN": "https://mesh.example:8443/", "PROOFMESH_PORT": "8181"},
             "打开 https://mesh.example:8443/admin"),
            ({"PROOFMESH_ORIGIN": "https://mesh.example", "PROOFMESH_PUBLIC_URL": "https://ops.example/panel/"},
             "打开 https://ops.example/panel/admin"),
            ({"PROOFMESH_PORT": "0"}, "docker compose port web 8080"),
            ({"PROOFMESH_PORT": "8181-8182"}, "docker compose port web 8080"),
        )
        executable = os.getenv("DOCKER_COMPOSE")
        compose = [executable] if executable else ["docker", "compose"]
        for overrides, expected in fixtures:
            with self.subTest(overrides=overrides):
                render = subprocess.run(
                    [*compose, "--env-file", str(self.env_file), "config", "--format", "json"],
                    cwd=ROOT, env={**self.env, **overrides}, check=True,
                    capture_output=True, encoding="utf-8", timeout=30,
                )
                host = json.loads(render.stdout)["services"]["host"]["environment"]
                self.assertEqual(host["PROOFMESH_ORIGIN"], overrides.get("PROOFMESH_ORIGIN", ""))
                self.assertIn(expected + " ", self.notice(host))

    def test_standalone_notice(self):
        env = {"PROOFMESH_DATABASE_URL": "postgresql://fixture@127.0.0.1/fixture"}
        self.assertIn("打开 http://127.0.0.1:8788/admin ", self.notice(env))
        self.assertIn("打开 https://origin.example/admin ", self.notice({
            **env, "PROOFMESH_ORIGIN": "https://origin.example/",
        }))
        self.assertIn("打开 https://legacy.example/panel/admin ", self.notice({
            **env, "PROOFMESH_PUBLIC_URL": "https://legacy.example/panel/",
            "PROOFMESH_ORIGIN": "https://origin.example",
        }))

    def test_bootstrap_cli_override(self):
        result = subprocess.run(
            [sys.executable, str(ROOT / "host/bootstrap.py"), "--first-run-notice",
             "--state-dir", str(self.root), "--base-url", "https://explicit.example/panel/"],
            env={**self.env, "PROOFMESH_PUBLIC_URL": "https://legacy.example",
                 "PROOFMESH_ORIGIN": "https://origin.example"},
            check=True, capture_output=True, encoding="utf-8", timeout=30,
        )
        self.assertIn("打开 https://explicit.example/panel/admin ", result.stderr)


if __name__ == "__main__":
    unittest.main()
