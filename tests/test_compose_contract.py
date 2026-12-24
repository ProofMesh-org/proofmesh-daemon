"""Contract tests for the rendered server stack and the image health probes.

Two layers are exercised:

* static text checks on ``compose.yml`` and both Dockerfiles: the stack is
  exactly db/host/web, the state volume is mounted only by host at /state,
  artifacts are mounted read-only on host only, no verifier/Host token
  environment variables or credential file names appear, and each Dockerfile
  defines a HEALTHCHECK whose probe and timing match the Compose healthcheck
  (so a bare ``docker run`` is not left unprotected);
* dynamic ``docker compose config --format json`` checks rendered from a
  temporary env file (never the repository's ``.env``): the same invariants
  plus default loopback bindings/ports and the required-variable refusals.

The static tests always run. The rendered tests skip locally when
``docker compose`` is unavailable, but FAIL under CI (``CI`` set) instead of
silently losing coverage.

``python tests/test_compose_contract.py`` and ``pytest -q`` both work.
"""

from __future__ import annotations

import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[1]
COMPOSE_FILE = ROOT / "compose.yml"
HOST_DOCKERFILE = ROOT / "host" / "Dockerfile"
WEB_DOCKERFILE = ROOT / "web" / "Dockerfile"

HOST_PROBE = ["CMD", "python", "/opt/proofmesh/host/healthcheck.py"]
WEB_PROBE = ["CMD", "wget", "-q", "-O", "-", "http://127.0.0.1:8080/healthz"]

FORBIDDEN_ENV = {
    "PROOFMESH_IMAGE_TIER",
    "PROOFMESH_VERIFIER_IMAGE",
    "PROOFMESH_VERIFIER_TOKEN_FILE",
    "PROOFMESH_VERIFIER_TOKEN",
    "PM_VERIFY_WORKER_TOKEN",
    "PM_DRAFT_PAT",
    "PROOFMESH_RUST_HOST_TOKEN",
    "PROOFMESH_TOKEN",
    "PROOFMESH_RUST_MEMBER_TOKENS",
}
FORBIDDEN_VOLUME_NAMES = {"verifier.token", "host.token", "tokens.json"}
FORBIDDEN_TARGETS = {"/run/proofmesh/token"}

# A clean base environment: the caller's PROOFMESH_* / POSTGRES_* / COMPOSE_*
# variables must not influence the defaults under test. Docker connection
# variables (DOCKER_HOST, DOCKER_CONFIG, ...) and PATH are kept.
BASE_ENV = {
    key: value
    for key, value in os.environ.items()
    if not key.startswith(("PROOFMESH_", "POSTGRES_", "COMPOSE_"))
}


def _compose_command():
    explicit = os.getenv("DOCKER_COMPOSE")
    if explicit:
        return [explicit]
    docker = shutil.which("docker")
    if not docker:
        return None
    return [docker, "compose"]


def _compose_available(command):
    if not command:
        return False
    try:
        result = subprocess.run(
            [*command, "version"], cwd=ROOT, capture_output=True, timeout=20
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


COMPOSE = _compose_command()
COMPOSE_AVAILABLE = _compose_available(COMPOSE)


def strip_comment_lines(text):
    return "\n".join(
        line for line in text.splitlines() if not line.lstrip().startswith("#")
    )


def compose_service_blocks(text=None):
    """Split compose.yml's ``services:`` mapping into per-service text blocks.

    Only the repository's simple block style is needed; this keeps the static
    checks independent of PyYAML, which the test environment does not require.
    """
    text = COMPOSE_FILE.read_text(encoding="utf-8") if text is None else text
    lines = text.splitlines()
    try:
        index = next(i for i, line in enumerate(lines) if line == "services:")
    except StopIteration:
        raise AssertionError("compose.yml has no top-level services: section") from None
    blocks = {}
    current = None
    for line in lines[index + 1:]:
        if line and not line.startswith(" "):
            break
        match = re.match(r"^  ([A-Za-z0-9_-]+):\s*$", line)
        if match:
            current = match.group(1)
            blocks[current] = []
        elif current is not None:
            blocks[current].append(line)
    return {name: "\n".join(body) for name, body in blocks.items()}


def compose_healthcheck_static(block):
    """Read one service's healthcheck mapping from its static text block."""
    test_match = re.search(r"(?m)^\s+test:\s*(\[[^\n]*\])\s*$", block)
    if not test_match:
        raise AssertionError("service has no healthcheck test list")
    fields = {"test": json.loads(test_match.group(1))}
    for key in ("interval", "timeout", "retries", "start_period"):
        match = re.search(rf"(?m)^\s+{key}:\s*(\S+)\s*$", block)
        if not match:
            raise AssertionError(f"service healthcheck has no {key}")
        fields[key] = match.group(1)
    return fields


def dockerfile_healthcheck(path):
    """Return (flags, command) for a Dockerfile's HEALTHCHECK instruction."""
    instructions = []
    pending = ""
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not pending and (not line or line.startswith("#")):
            continue
        pending = f"{pending} {line}" if pending else line
        if pending.endswith("\\"):
            pending = pending[:-1].rstrip()
            continue
        instructions.append(pending)
        pending = ""
    if pending:
        instructions.append(pending)

    for instruction in instructions:
        if not instruction.upper().startswith("HEALTHCHECK "):
            continue
        body = instruction.split(None, 1)[1].strip()
        flags = {}
        while body.startswith("--"):
            option, _, body = body.partition(" ")
            key, separator, value = option[2:].partition("=")
            if not separator:
                raise AssertionError(f"{path.name} has a HEALTHCHECK option without a value")
            flags[key] = value
            body = body.strip()
        command = body
        if command.upper().startswith("CMD "):
            command = command[4:].strip()
        return flags, command
    raise AssertionError(f"{path.name} defines no HEALTHCHECK instruction")


def dockerfile_exec_command(command, path):
    """Decode an exec-form HEALTHCHECK CMD list; shell form is an error here."""
    if not command.startswith("["):
        raise AssertionError(f"{path.name} HEALTHCHECK CMD must be exec form")
    parsed = json.loads(command)
    if not (isinstance(parsed, list) and parsed
            and all(isinstance(part, str) for part in parsed)):
        raise AssertionError(f"{path.name} HEALTHCHECK CMD is not a string list")
    return parsed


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


DOCKERFILE_TIMING_FLAGS = (
    ("interval", "interval", duration_seconds),
    ("timeout", "timeout", duration_seconds),
    ("start-period", "start_period", duration_seconds),
    ("retries", "retries", int),
)


class StaticComposeContractTests(unittest.TestCase):
    """Text-level contracts that do not require Docker."""

    @classmethod
    def setUpClass(cls):
        cls.text = COMPOSE_FILE.read_text(encoding="utf-8")
        cls.runtime_text = strip_comment_lines(cls.text)
        cls.blocks = compose_service_blocks(cls.text)

    def test_services_are_exactly_db_host_web(self):
        self.assertEqual(set(self.blocks), {"db", "host", "web"})

    def test_state_and_artifacts_mounts_static(self):
        host = self.blocks["host"]
        self.assertRegex(host, r"(?m)^\s*-\s*state:/state\s*$")
        self.assertRegex(host, r"(?m)^\s*-\s*artifacts:/artifacts:ro\s*$")
        for name in ("db", "web"):
            block = strip_comment_lines(self.blocks[name])
            self.assertNotRegex(block, r"(?m)^\s*-\s*state:")
            self.assertNotRegex(block, r"(?m)^\s*-\s*artifacts:")

    def test_host_healthcheck_is_the_python_probe(self):
        probe = compose_healthcheck_static(self.blocks["host"])
        self.assertEqual(probe["test"], HOST_PROBE)
        self.assertIn("/opt/proofmesh/host/healthcheck.py", self.blocks["host"])

    def test_dockerfile_healthchecks_match_static_compose_probes(self):
        expectations = (
            ("host", HOST_DOCKERFILE, True),
            ("web", WEB_DOCKERFILE, False),
            ("db", None, False),
        )
        for service, dockerfile, exec_form in expectations:
            if dockerfile is None:
                # The database image's healthcheck is not built by this repo;
                # ensure the compose probe is at least present and valid.
                probe = compose_healthcheck_static(self.blocks[service])["test"]
                self.assertEqual(probe[0], "CMD-SHELL")
                self.assertIn("pg_isready", probe[1])
                continue
            with self.subTest(service=service):
                compose_probe = compose_healthcheck_static(self.blocks[service])
                flags, command = dockerfile_healthcheck(dockerfile)
                for flag_key, compose_key, convert in DOCKERFILE_TIMING_FLAGS:
                    self.assertIn(flag_key, flags, f"{dockerfile.name} lacks --{flag_key}")
                    self.assertEqual(
                        convert(flags[flag_key]),
                        convert(compose_probe[compose_key]),
                        f"{dockerfile.name} {flag_key} drifted from compose.yml {compose_key}",
                    )
                if exec_form:
                    self.assertEqual(
                        ["CMD", *dockerfile_exec_command(command, dockerfile)],
                        compose_probe["test"],
                    )
                else:
                    self.assertIn("wget", command)
                    self.assertIn("/healthz", command)
                    compose_command = " ".join(compose_probe["test"][1:])
                    self.assertIn(compose_command, command)

    def test_no_forbidden_credential_names_outside_comments(self):
        for name in sorted(FORBIDDEN_ENV | FORBIDDEN_VOLUME_NAMES | FORBIDDEN_TARGETS):
            with self.subTest(name=name):
                self.assertNotIn(name, self.runtime_text)


class RenderedComposeContractTests(unittest.TestCase):
    """Contracts checked on ``docker compose config --format json`` output."""

    @classmethod
    def setUpClass(cls):
        if not COMPOSE_AVAILABLE:
            if os.environ.get("CI"):
                raise AssertionError(
                    "CI requires docker compose for the rendered stack contract tests, "
                    "but docker compose is unavailable"
                )
            raise unittest.SkipTest(
                "docker compose is unavailable; skipping rendered stack contract tests "
                "(static compose tests still run)"
            )
        directory = TemporaryDirectory(prefix="pm-compose-contract-")
        cls.addClassCleanup(directory.cleanup)
        cls.tempdir = Path(directory.name)
        cls.env_file = cls.tempdir / "valid.env"
        cls.env_file.write_text(
            "POSTGRES_PASSWORD=ci-only\n"
            "PROOFMESH_HOST_IMAGE=example.invalid/host:ci\n",
            encoding="utf-8",
        )

    def render(self, *args, env_file=None, overrides=None):
        command = [
            *COMPOSE,
            "--env-file", str(env_file or self.env_file),
            "-f", str(COMPOSE_FILE),
            "config", *args,
        ]
        try:
            result = subprocess.run(
                command,
                cwd=ROOT,
                env={**BASE_ENV, **(overrides or {})},
                capture_output=True,
                encoding="utf-8",
                timeout=60,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            self.fail(f"docker compose config could not run ({type(exc).__name__})")
        return result

    def render_json(self, overrides=None, env_file=None):
        result = self.render("--format", "json", overrides=overrides, env_file=env_file)
        self.assertEqual(
            result.returncode, 0,
            f"docker compose config failed (exit {result.returncode}): {result.stderr.strip()}",
        )
        return json.loads(result.stdout)

    def test_rendered_services_and_volumes_are_exact(self):
        doc = self.render_json()
        self.assertEqual(set(doc["services"]), {"db", "host", "web"})
        self.assertEqual(set(doc["volumes"]), {"db", "state", "artifacts"})
        self.assertEqual(doc["volumes"]["state"]["name"], "proofmesh_state")

    def test_rendered_state_volume_is_host_private_at_state(self):
        services = self.render_json()["services"]
        mounted = {
            name: [
                volume for volume in (service.get("volumes") or [])
                if volume.get("source") == "state"
            ]
            for name, service in services.items()
        }
        host_state = mounted["host"]
        self.assertEqual(len(host_state), 1, "host must mount state exactly once")
        self.assertEqual(host_state[0].get("type"), "volume")
        self.assertEqual(host_state[0].get("target"), "/state")
        self.assertFalse(host_state[0].get("read_only", False),
                         "state volume must not be read-only for the Host")
        self.assertEqual(
            {volume.get("target") for volume in services["host"].get("volumes") or []},
            {"/state", "/artifacts"},
        )
        for name in ("db", "web"):
            with self.subTest(service=name):
                self.assertEqual(mounted[name], [], f"{name} must not mount state")
                self.assertFalse(
                    any(volume.get("target") == "/state"
                        for volume in services[name].get("volumes") or []),
                    f"{name} must not mount anything at /state",
                )

    def test_rendered_artifacts_volume_is_read_only_on_host_only(self):
        services = self.render_json()["services"]
        host_artifacts = [
            volume for volume in services["host"].get("volumes") or []
            if volume.get("source") == "artifacts"
        ]
        self.assertEqual(len(host_artifacts), 1)
        self.assertEqual(host_artifacts[0].get("type"), "volume")
        self.assertEqual(host_artifacts[0].get("target"), "/artifacts")
        self.assertIs(host_artifacts[0].get("read_only"), True,
                      "artifacts must be mounted read-only")
        for name in ("db", "web"):
            with self.subTest(service=name):
                volumes = services[name].get("volumes") or []
                self.assertFalse(
                    any(volume.get("source") == "artifacts"
                        or volume.get("target") == "/artifacts" for volume in volumes),
                    f"{name} must not mount artifacts",
                )

    def test_rendered_healthcheck_probes_are_exact(self):
        services = self.render_json()["services"]
        self.assertEqual(services["host"]["healthcheck"]["test"], HOST_PROBE)
        self.assertEqual(services["web"]["healthcheck"]["test"], WEB_PROBE)
        db_probe = services["db"]["healthcheck"]["test"]
        self.assertEqual(db_probe[0], "CMD-SHELL")
        self.assertIn("pg_isready", db_probe[1])

    def test_dockerfile_healthchecks_match_rendered_compose(self):
        services = self.render_json()["services"]
        for service, dockerfile, exec_form in (
            ("host", HOST_DOCKERFILE, True),
            ("web", WEB_DOCKERFILE, False),
        ):
            with self.subTest(service=service):
                compose_health = services[service]["healthcheck"]
                flags, command = dockerfile_healthcheck(dockerfile)
                for flag_key, compose_key, convert in DOCKERFILE_TIMING_FLAGS:
                    self.assertEqual(
                        convert(flags[flag_key]),
                        convert(compose_health[compose_key]),
                        f"{dockerfile.name} {flag_key} drifted from rendered {service} healthcheck",
                    )
                if exec_form:
                    self.assertEqual(
                        compose_health["test"],
                        ["CMD", *dockerfile_exec_command(command, dockerfile)],
                    )
                else:
                    self.assertIn(" ".join(compose_health["test"][1:]), command)

    def test_rendered_defaults_are_loopback_and_expected_ports(self):
        services = self.render_json()["services"]
        environment = services["host"]["environment"]
        self.assertEqual(environment["PROOFMESH_PUBLIC_URL"], "")
        self.assertEqual(environment["PROOFMESH_BIND"], "127.0.0.1")
        self.assertEqual(environment["PROOFMESH_PORT"], "8080")
        web_port = services["web"]["ports"][0]
        self.assertEqual(web_port["host_ip"], "127.0.0.1")
        self.assertEqual(str(web_port["published"]), "8080")
        self.assertEqual(int(web_port["target"]), 8080)

    def test_rendered_config_has_no_forbidden_credentials_or_paths(self):
        doc = self.render_json()
        services = doc["services"]
        for name, service in services.items():
            with self.subTest(service=name):
                environment = service.get("environment") or {}
                unexpected = FORBIDDEN_ENV.intersection(environment)
                self.assertFalse(unexpected, f"{name} has forbidden env keys: {sorted(unexpected)}")
                for volume in service.get("volumes") or []:
                    for key in ("source", "target"):
                        path = PurePosixPath(str(volume.get(key, "")))
                        self.assertNotIn(path.name, FORBIDDEN_VOLUME_NAMES)
                        self.assertNotIn(str(path), FORBIDDEN_TARGETS)
        rendered = json.dumps(doc, ensure_ascii=False)
        for name in sorted(FORBIDDEN_ENV | FORBIDDEN_VOLUME_NAMES | FORBIDDEN_TARGETS):
            with self.subTest(rendered_name=name):
                self.assertNotIn(name, rendered)

    def test_required_env_negative_checks_refuse_to_render(self):
        positive = self.render()
        self.assertEqual(
            positive.returncode, 0,
            f"compose must render with valid env first (exit {positive.returncode})",
        )
        missing_password = self.tempdir / "no-password.env"
        missing_password.write_text(
            "PROOFMESH_HOST_IMAGE=example.invalid/host:ci\n", encoding="utf-8"
        )
        missing_image = self.tempdir / "no-image.env"
        missing_image.write_text("POSTGRES_PASSWORD=ci-only\n", encoding="utf-8")
        for env_file, missing in (
            (missing_password, "POSTGRES_PASSWORD"),
            (missing_image, "PROOFMESH_HOST_IMAGE"),
        ):
            with self.subTest(missing=missing):
                result = self.render(env_file=env_file)
                self.assertNotEqual(
                    result.returncode, 0,
                    f"compose rendered despite missing {missing}",
                )
                self.assertIn(
                    missing, result.stderr,
                    f"compose refusal did not mention the missing requirement {missing}",
                )


if __name__ == "__main__":
    unittest.main()
