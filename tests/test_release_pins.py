"""Regression tests for release-pins.json, workflow SHA pinning, cargo --locked,
and compose/.env/Dockerfile config convergence (PR-W4-04-PD / T09 C-035, C-050, BLIND-J5-09).
"""

from __future__ import annotations

import json
from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parents[1]
RELEASE_PINS = ROOT / "release-pins.json"
COMPOSE_FILE = ROOT / "compose.yml"
ENV_EXAMPLE = ROOT / ".env.example"
HOST_DOCKERFILE = ROOT / "host/Dockerfile"
README_FILE = ROOT / "README.md"
WORKFLOWS_DIR = ROOT / ".github/workflows"

SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
USES_RE = re.compile(r"^\s*-?\s*uses:\s*(\S+)")
STALE_ENGINE_SHA = "120c92f0053fba1040dfe200c4a6f2631e2a315b"


class ReleasePinsAndWorkflowHardeningTests(unittest.TestCase):
    def test_release_pins_valid_40_char_shas(self):
        pins = json.loads(RELEASE_PINS.read_text(encoding="utf-8"))
        self.assertEqual(pins.get("schema_version"), 1)
        for key in ("engine_commit", "web_commit", "verifier_commit", "client_commit"):
            value = pins.get(key)
            self.assertIsInstance(value, str, f"missing or non-string {key}")
            self.assertRegex(value, SHA40_RE, f"{key} must be a 40-char lowercase hex SHA")
            self.assertNotEqual(value, STALE_ENGINE_SHA)

    def test_workflows_pin_all_actions_to_40_char_shas_and_read_release_pins(self):
        workflows = sorted(WORKFLOWS_DIR.glob("*.yml"))
        self.assertEqual([w.name for w in workflows], ["ci.yml", "images.yml"])

        for workflow in workflows:
            text = workflow.read_text(encoding="utf-8")
            with self.subTest(workflow=workflow.name):
                self.assertNotIn(STALE_ENGINE_SHA, text)
                self.assertNotRegex(text, r"(?m)^\s*ref:\s*dev\b")
                self.assertNotIn("docker/setup-qemu-action", text)
                self.assertIn("release-pins.json", text)

                uses_matches = []
                lines = text.splitlines()
                for idx, line in enumerate(lines, 1):
                    match = USES_RE.match(line)
                    if not match:
                        continue
                    ref = match.group(1)
                    uses_matches.append(ref)
                    self.assertRegex(
                        ref,
                        r"^[^@]+@[0-9a-f]{40}$",
                        f"{workflow.name}:{idx} uses unpinned action {ref!r}",
                    )
                    if ref.startswith("actions/checkout@"):
                        window = "\n".join(lines[idx : idx + 8])
                        self.assertIn(
                            "persist-credentials: false",
                            window,
                            f"{workflow.name}:{idx} checkout missing persist-credentials: false",
                        )
                self.assertGreater(len(uses_matches), 0)

        images_text = (WORKFLOWS_DIR / "images.yml").read_text(encoding="utf-8")
        self.assertIn("- 'release-pins.json'", images_text)
        self.assertIn("ubuntu-24.04-arm", images_text)
        self.assertIn("docker buildx imagetools create", images_text)

    def test_web_image_tag_distinguishes_sources_and_publish_attempts(self):
        workflow = (WORKFLOWS_DIR / "images.yml").read_text(encoding="utf-8")
        prefix = re.search(r"(?m)^ +tag_prefix: (.+)$", workflow).group(1)
        template = re.search(r"(?m)^ +TAG: (.+)$", workflow).group(1)
        template = template.replace("${{ needs.plan.outputs.tag_prefix }}", prefix)

        def render(web, daemon, run="12345678901234567890", attempt="1"):
            tag = (
                template.replace("${{ steps.ref.outputs.full_commit }}", web)
                .replace("${{ github.sha }}", daemon)
                .replace("${{ github.run_id }}", run)
                .replace("${{ github.run_attempt }}", attempt)
            )
            self.assertLessEqual(len(tag), 128)
            self.assertRegex(tag, r"^web-[a-z0-9-]+$")
            self.assertIn(web, tag)
            self.assertIn(daemon, tag)
            return tag

        web, daemon = "a" * 40, "b" * 40
        first = render(web, daemon)
        self.assertNotEqual(first, render(web, daemon[:-1] + "c"))
        self.assertNotEqual(first, render(web[:-1] + "c", daemon))
        self.assertNotEqual(first, render(web, daemon, run="2"))
        self.assertNotEqual(first, render(web, daemon, attempt="2"))
        self.assertIn("WEB_ALIAS: web-${{ needs.plan.outputs.commit }}", workflow)
        for tag in ("${TAG}", "${WEB_ALIAS}", "web-latest"):
            self.assertIn('-t "${IMAGE}:' + tag + '"', workflow)

    def test_web_image_release_record_uses_the_published_index(self):
        workflow = (WORKFLOWS_DIR / "images.yml").read_text(encoding="utf-8")
        self.assertIn('imagetools inspect "${IMAGE}:${TAG}"', workflow)
        self.assertIn('[[ "$index_digest" =~ ^sha256:[a-f0-9]{64}$ ]]', workflow)
        self.assertIn("WEB_COMMIT: ${{ needs.plan.outputs.full_commit }}", workflow)
        self.assertIn("web_commit: env.WEB_COMMIT", workflow)
        self.assertIn("daemon_commit: env.GITHUB_SHA", workflow)
        self.assertIn('--arg index "$index_digest"', workflow)
        self.assertIn('image: (env.IMAGE + "@" + $index)', workflow)
        self.assertIn('native_digests: {"linux/amd64": $amd64, "linux/arm64": $arm64}', workflow)
        self.assertIn("path: ${{ runner.temp }}/web-image.json", workflow)

    def test_complete_stack_requires_explicit_matched_image_pair(self):
        compose = COMPOSE_FILE.read_text(encoding="utf-8")
        example = ENV_EXAMPLE.read_text(encoding="utf-8")
        for variable in ("PROOFMESH_HOST_IMAGE", "PROOFMESH_WEB_IMAGE"):
            self.assertIn("${" + variable + ":?", compose)
            self.assertRegex(example, rf"(?m)^{variable}=$")
        self.assertNotIn("web-latest", compose)
        images = (WORKFLOWS_DIR / "images.yml").read_text(encoding="utf-8")
        self.assertIn("WEB_COMMIT=${{ needs.plan.outputs.full_commit }}", images)

    def test_ci_builds_old_pinned_images_and_runs_upgrade_smoke(self):
        baseline = json.loads((ROOT / "tests/fixtures/upgrade-v4.2.1.json").read_text())
        self.assertEqual(baseline["version"], "4.2.1")
        self.assertEqual(baseline["schema_version"], 32)
        for key in ("engine_commit", "web_commit"):
            self.assertRegex(baseline[key], SHA40_RE)
        ci = (WORKFLOWS_DIR / "ci.yml").read_text(encoding="utf-8")
        self.assertIn("tests/fixtures/upgrade-v4.2.1.json", ci)
        self.assertIn("check_host_build_context.py engine-src engine-old", ci)
        self.assertIn("ref: ${{ steps.pins.outputs.old_engine }}", ci)
        self.assertIn("ref: ${{ steps.pins.outputs.old_web }}", ci)
        self.assertIn("PROOFMESH_UPGRADE_FROM_HOST_IMAGE: proofmesh-daemon:host-upgrade-from", ci)
        self.assertIn("PROOFMESH_UPGRADE_FROM_WEB_IMAGE: proofmesh-daemon:web-upgrade-from", ci)
        self.assertIn("PROOFMESH_ROLLBACK_WEB_IMAGE: proofmesh-daemon:web-upgrade-from", ci)
        self.assertIn("tests/fixtures/web.Dockerfile.pre25", ci)
        self.assertIn("cap_net_bind_service=ep", ci)
        self.assertIn("  bootstrap:", ci)
        self.assertIn("test_bootstrap*.py", ci)
        self.assertIn("needs: [compose, bootstrap]", ci)
        self.assertIn("engine-src/proofmesh/schema/sql/manifest.json", ci)
        self.assertEqual(ci.count("python3 daemon/tests/smoke_stack.py"), 2)

    def test_cargo_invocations_enforce_locked_everywhere(self):
        targets = [HOST_DOCKERFILE, *sorted(WORKFLOWS_DIR.glob("*.yml"))]
        cargo_cmd_re = re.compile(
            r"\bcargo\s+(build|test|check|clippy|run|install|bench|doc|metadata|fetch)\b[^\n]*"
        )
        found = 0
        for path in targets:
            text = path.read_text(encoding="utf-8")
            for idx, line in enumerate(text.splitlines(), 1):
                stripped = line.strip()
                if stripped.startswith("#"):
                    continue
                for match in cargo_cmd_re.finditer(line):
                    found += 1
                    self.assertIn(
                        "--locked",
                        match.group(0),
                        f"{path.name}:{idx} cargo invocation missing --locked: {match.group(0)!r}",
                    )
        self.assertGreaterEqual(found, 1)

    def test_compose_env_and_dockerfile_drop_dead_artifacts_and_deprecated_routes(self):
        compose = COMPOSE_FILE.read_text(encoding="utf-8")
        env_example = ENV_EXAMPLE.read_text(encoding="utf-8")
        host_dockerfile = HOST_DOCKERFILE.read_text(encoding="utf-8")

        self.assertNotIn("PROOFMESH_CLIENT_ARTIFACTS_DIR", compose)
        self.assertNotIn("PROOFMESH_RUST_ROUTES", compose)
        self.assertNotIn("artifacts:/artifacts", compose)
        self.assertNotRegex(compose, r"(?m)^\s*artifacts:\s*\{\}\s*$")
        self.assertIn("PROOFMESH_CAPABILITIES: ${PROOFMESH_CAPABILITIES:-core}", compose)

        self.assertNotIn("PROOFMESH_CLIENT_ARTIFACTS_DIR", env_example)
        self.assertNotIn("PROOFMESH_RUST_ROUTES", env_example)
        self.assertIn("#PROOFMESH_CAPABILITIES=core,admin-control", env_example)

        self.assertNotIn("/artifacts", host_dockerfile)
        self.assertIn("cargo build --locked --release -p pm-host", host_dockerfile)
        self.assertIn("COPY proofmesh/schema/sql /src/proofmesh/schema/sql", host_dockerfile)
        self.assertIn("COPY contracts /src/contracts", host_dockerfile)

    def test_readme_aligned_with_release_pins_and_capabilities(self):
        readme = README_FILE.read_text(encoding="utf-8")
        # README must use the same source of truth as CI, even after the
        # release bot changes only release-pins.json.
        for variable, key, checkout in (
            ("engine_commit", "engine_commit", "../ProofMesh"),
            ("web_commit", "web_commit", "../proofmesh-web"),
        ):
            self.assertIn(f"{variable}=\"$(jq -er '.{key}' release-pins.json)\"", readme)
            self.assertIn(f'git -C {checkout} switch --detach "${variable}"', readme)
            self.assertIn(f'git -C {checkout} rev-parse HEAD', readme)
        self.assertNotRegex(readme, r"(?m)^git .*switch --detach [0-9a-f]{40}$")
        self.assertNotIn(STALE_ENGINE_SHA, readme)
        self.assertNotIn("--branch dev", readme)
        self.assertNotIn("/tree/dev", readme)
        self.assertNotIn("/blob/dev", readme)
        self.assertNotIn("PROOFMESH_RUST_ROUTES", readme)
        self.assertNotIn("PROOFMESH_CLIENT_ARTIFACTS_DIR", readme)
        self.assertIn("PROOFMESH_CAPABILITIES=core,admin-control", readme)
        self.assertIn("PROOFMESH_RUST_BIND", readme)


if __name__ == "__main__":
    unittest.main()
