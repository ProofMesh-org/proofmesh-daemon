"""Render the real Compose model with synthetic inputs and check deployment boundaries."""
import json
from pathlib import Path
import re
import shlex
import subprocess
from tempfile import TemporaryDirectory
import unittest

from test_first_run_notice import BASE_ENV, COMPOSE

ROOT = Path(__file__).resolve().parents[1]
REQUIRED = {
    "PROOFMESH_HOST_IMAGE": "example.invalid/host:ci",
    "PROOFMESH_WEB_IMAGE": "example.invalid/web:ci",
    "POSTGRES_PASSWORD": "local-fixture",
}


def duration_seconds(value):
    """Normalize Dockerfile/Compose durations such as ``60s`` and ``1m0s``."""
    if isinstance(value, (int, float)):
        # Older Compose JSON encodes durations as nanoseconds.
        return float(value) / 1_000_000_000
    units = {
        "ns": 1e-9, "us": 1e-6, "µs": 1e-6, "ms": 1e-3,
        "s": 1.0, "m": 60.0, "h": 3600.0,
    }
    matches = re.findall(r"([0-9]+(?:\.[0-9]+)?)(ns|us|µs|ms|s|m|h)", str(value))
    if not matches or "".join(number + unit for number, unit in matches) != str(value):
        raise AssertionError(f"unrecognized duration: {value!r}")
    return sum(float(number) * units[unit] for number, unit in matches)


@unittest.skipUnless(COMPOSE, "docker compose is required to validate the stack")
class DeploymentTests(unittest.TestCase):
    def render(self, values):
        return subprocess.run(
            [*COMPOSE, "-f", "compose.yml", "--env-file", ".env.example",
             "config", "--format", "json"], cwd=ROOT,
            env={**BASE_ENV, **values}, text=True, capture_output=True, timeout=20,
        )

    def test_each_required_value_is_enforced(self):
        for key in REQUIRED:
            for empty in (False, True):
                values = REQUIRED.copy()
                if empty:
                    values[key] = ""
                else:
                    del values[key]
                with self.subTest(key=key, empty=empty):
                    result = self.render(values)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(key, result.stderr)

    def test_private_volumes_ports_and_processes(self):
        result = self.render(REQUIRED)
        self.assertEqual(result.returncode, 0)
        model = json.loads(result.stdout)
        services = model["services"]
        self.assertEqual(set(services), {"db", "host", "web"})
        self.assertEqual(set(model["volumes"]), {"db", "state"})
        self.assertFalse(model.get("secrets"))
        self.assertNotEqual(model["volumes"]["db"]["name"], model["volumes"]["state"]["name"])
        mounts = {"host": [("volume", "state", "/state")],
                  "db": [("volume", "db", "/var/lib/postgresql/data")], "web": []}
        for name, svc in services.items():
            with self.subTest(service=name):
                self.assertEqual(svc["restart"], "unless-stopped")
                self.assertFalse(svc.get("privileged") or svc.get("secrets"))
                if name == "web":
                    self.assertEqual(svc.get("cap_add"), ["NET_BIND_SERVICE"])
                else:
                    self.assertFalse(svc.get("cap_add"))
                self.assertFalse(svc.get("volumes_from") or svc.get("network_mode") or svc.get("pid"))
                self.assertEqual([(v["type"], v["source"], v["target"])
                                  for v in svc.get("volumes", [])], mounts[name])
                self.assertFalse(any(v.get("read_only") for v in svc.get("volumes", [])))
                self.assertFalse(svc["healthcheck"].get("disable"))
                if name != "web":
                    self.assertFalse(svc.get("ports"))
                if name != "db":
                    self.assertEqual(svc["user"], "1000:1000")
                    self.assertEqual(svc["cap_drop"], ["ALL"])
                    self.assertIn("no-new-privileges:true", svc["security_opt"])
                    self.assertEqual(svc["image"], REQUIRED[f"PROOFMESH_{name.upper()}_IMAGE"])
        host, db, web = (services[name] for name in ("host", "db", "web"))
        self.assertRegex(db["image"], r"^postgres:16@sha256:[a-f0-9]{64}$")
        self.assertEqual(host["depends_on"]["db"]["condition"], "service_healthy")
        self.assertIn("host", web["depends_on"])
        self.assertEqual(host["stop_grace_period"], "30s")
        self.assertEqual(host["healthcheck"]["test"], ["CMD", "python", "/opt/proofmesh/host/healthcheck.py"])
        self.assertIn("pg_isready -h 127.0.0.1", db["healthcheck"]["test"][1])
        self.assertEqual(web["healthcheck"]["test"], ["CMD", "wget", "-Y", "off", "-q", "-O", "-", "http://127.0.0.1:8080/healthz"])
        port, = web["ports"]
        self.assertEqual((port["host_ip"], str(port["published"]), port["target"], port["protocol"]),
                         ("127.0.0.1", "8080", 8080, "tcp"))
        self.assertEqual(web["environment"], {
            "PROOFMESH_UPSTREAM": "host:8788", "PROOFMESH_VERIFIER_UPSTREAM": "",
            "NO_PROXY": "*", "no_proxy": "*",
        })
        self.assertEqual(set(db["environment"]), {"POSTGRES_USER", "POSTGRES_DB", "POSTGRES_PASSWORD"})
        env = host["environment"]
        self.assertEqual(set(env), {
            "PROOFMESH_DATABASE_URL", "PROOFMESH_DB_WAIT_SECONDS", "PROOFMESH_STATE_DIR",
            "PROOFMESH_RUST_BIND", "PROOFMESH_RUST_ALLOW_PUBLIC_BIND", "PROOFMESH_CAPABILITIES",
            "PROOFMESH_RUST_CLIENT_ARTIFACTS", "PROOFMESH_ORIGIN", "PROOFMESH_PUBLIC_URL",
            "PROOFMESH_BIND", "PROOFMESH_PORT", "RUST_LOG",
        })
        self.assertEqual(env["PROOFMESH_STATE_DIR"], "/state")
        self.assertEqual(env["PROOFMESH_RUST_BIND"], "0.0.0.0:8788")
        self.assertEqual(env["PROOFMESH_CAPABILITIES"], "core")
        self.assertEqual(env["PROOFMESH_PUBLIC_URL"], "")
        self.assertEqual(env["PROOFMESH_BIND"], port["host_ip"])
        self.assertEqual(env["PROOFMESH_PORT"], str(port["published"]))
        db_env = db["environment"]
        self.assertEqual(env["PROOFMESH_DATABASE_URL"],
                         f"postgresql://{db_env['POSTGRES_USER']}:{REQUIRED['POSTGRES_PASSWORD']}"
                         f"@db:5432/{db_env['POSTGRES_DB']}")

    def test_image_healthchecks_match_compose(self):
        result = self.render(REQUIRED)
        self.assertEqual(result.returncode, 0)
        services = json.loads(result.stdout)["services"]
        for name in ("host", "web"):
            with self.subTest(service=name):
                probe = services[name]["healthcheck"]
                source = (ROOT / name / "Dockerfile").read_text().replace("\\\n", " ")
                checks = re.findall(r"^HEALTHCHECK\s+(.+)$", source, re.MULTILINE)
                self.assertEqual(len(checks), 1)
                flags, command = re.split(r"\s+CMD\s+", checks[0], maxsplit=1)
                options = dict(flag.split("=", 1) for flag in shlex.split(flags))
                self.assertEqual(int(options["--retries"]), probe["retries"])
                for key in ("interval", "timeout", "start_period"):
                    flag = "--" + key.replace("_", "-")
                    self.assertEqual(duration_seconds(options[flag]), duration_seconds(probe[key]), key)
                if name == "host":
                    self.assertEqual(["CMD", *json.loads(command)], probe["test"])
                else:
                    self.assertEqual(shlex.split(command),
                                     probe["test"][1:] + [">/dev/null", "||", "exit", "1"])

    def test_readme_checks_both_revisions_without_printing_configuration(self):
        section = (ROOT / "README.md").read_text().split("### 镜像来源检查", 1)[1]
        script = section.split("```sh\n", 1)[1].split("```", 1)[0]
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("compose.yml", "release-pins.json"):
                (root / name).write_bytes((ROOT / name).read_bytes())
            # Delegate config to real Compose and simulate only Docker image labels.
            docker = root / "docker"
            docker.write_text("""#!/usr/bin/env bash
set -eu
if [[ $1 == compose ]]; then
    shift
    exec "$COMPOSE_CLI" "$@"
fi
[[ $1 == image && $2 == inspect && $# == 5 ]]
case "$5" in
    "$PROOFMESH_HOST_IMAGE") pin=engine_commit ;;
    "$PROOFMESH_WEB_IMAGE") pin=web_commit ;;
    *) exit 2 ;;
esac
echo "$pin" >> checked
if [[ $pin == "$MISMATCH" ]]; then echo wrong; else jq -r ".$pin" release-pins.json; fi
""")
            docker.chmod(0o700)
            # Use a separate wrapper to support both the plugin and standalone CLI.
            wrapper = root / "compose"
            wrapper.write_text("#!/bin/sh\nexec " + shlex.join(COMPOSE) + ' "$@"\n')
            wrapper.chmod(0o700)
            for mismatch in ("", "engine_commit", "web_commit"):
                (root / "checked").write_text("")
                result = subprocess.run(
                    ["bash"], input=script, text=True, cwd=root, capture_output=True, timeout=20,
                    env={**BASE_ENV, **REQUIRED, "PATH": tmp + ":" + BASE_ENV["PATH"],
                         "COMPOSE_CLI": str(wrapper), "MISMATCH": mismatch},
                )
                self.assertEqual(result.returncode == 0, not mismatch)
                self.assertFalse(REQUIRED["POSTGRES_PASSWORD"] in result.stdout + result.stderr)
                expected = ["engine_commit"] if mismatch == "engine_commit" else ["engine_commit", "web_commit"]
                self.assertEqual((root / "checked").read_text().splitlines(), expected)

    def test_optional_worker_listener_is_web_only(self):
        address = "worker.example:8792"
        result = self.render({**REQUIRED, "PROOFMESH_VERIFIER_UPSTREAM": address,
                              "PM_VERIFY_WORKER_TOKEN": "never-forward-this",
                              "PROOFMESH_RUST_HOST_TOKEN": "never-forward-this"})
        self.assertEqual(result.returncode, 0)
        self.assertNotIn("never-forward-this", result.stdout)
        self.assertEqual(result.stdout.count(address), 1)
        self.assertEqual(json.loads(result.stdout)["services"]["web"]["environment"]
                         ["PROOFMESH_VERIFIER_UPSTREAM"], address)


class DeploymentDocsTests(unittest.TestCase):
    def test_verifier_ownership_and_rollback(self):
        readme = (ROOT / "README.md").read_text()
        for name in ("compose.yml", ".env.example"):
            text = (ROOT / name).read_text()
            self.assertIn("README.md#独立验证节点", text)
            self.assertNotRegex(text, r"Client v\d|菜单|PM_VERIFY_WORKER_TOKEN|PM_DRAFT_PAT")
        section = readme.split("## 独立验证节点\n", 1)[1].split("### ", 1)[0]
        self.assertIn("proofmesh-client#独立验证节点", section)
        self.assertIn("ProofMesh-Verifier/blob/main/deploy/README.md", section)
        self.assertIn("PM_VERIFY_WORKER_TOKEN_FILE=/run/secrets/draft_pat", section)
        self.assertNotRegex(section, r"Client v\d|菜单|--install verifier|PM_VERIFY_WORKER_TOKEN=")
        for marker in ("PROOFMESH_VERIFIER_UPSTREAM", "8792", "8791", "/v1/enroll"):
            self.assertIn(marker, section)
        upgrade = readme.split("## 更新服务端镜像", 1)[1].split("\n## ", 1)[0]
        for marker in ("回滚", "备份", "state", "--no-deps", "--check-migrations"):
            self.assertIn(marker, upgrade)

    def test_links_and_shell_examples(self):
        for doc in (ROOT / "README.md", ROOT / "docs/compose-capabilities.md"):
            text = doc.read_text()
            for link in re.findall(r"\]\(([^)]+)\)", text):
                if link.startswith("https://"):
                    continue
                file, _, anchor = link.partition("#")
                target = doc.parent / file if file else doc
                self.assertTrue(target.is_file(), link)
                if anchor:
                    self.assertRegex(target.read_text(), rf"(?m)^#+ {re.escape(anchor)}$")
            examples = re.findall(r"(?ms)^ *```sh\n(.*?)^ *```", text)
            self.assertTrue(examples)
            for script in examples:
                subprocess.run(["bash", "-n"], input=script, text=True, check=True)

    def test_build_images_use_multiarch_digest_references(self):
        for name, args in (("host", ("RUST_IMAGE", "PYTHON_IMAGE")), ("web", ("NODE_IMAGE", "CADDY_IMAGE"))):
            dockerfile = (ROOT / name / "Dockerfile").read_text()
            for arg in args:
                self.assertRegex(dockerfile, rf"(?m)^ARG {arg}=\S+@sha256:[a-f0-9]{{64}}$")
                self.assertIn("FROM ${" + arg + "}", dockerfile)
