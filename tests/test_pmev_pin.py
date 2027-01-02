"""Offline tests for pmev/pin.py. Never edit the checkout's edge.sha."""

import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from pmev import pin

ROOT = Path(__file__).resolve().parents[1]


class EdgePinTests(unittest.TestCase):
    SHA = b"0123456789abcdef" * 2 + b"01234567"

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = root / "edge.sha"

    def test_tracked_pin(self):
        self.assertRegex(pin.read_pin(), r"^[0-9a-f]{40}$")

    def test_reads_current_commit_with_or_without_one_lf(self):
        for sha, ending in ((self.SHA, b""), (b"f" * 40, b"\n")):
            self.path.write_bytes(sha + ending)
            self.assertEqual(pin.read_pin(self.path), sha.decode("ascii"))

    def test_invalid_pin(self):
        sha = self.SHA
        for data in (
            b"", b"dev", b"0" * 40, sha[:7], sha[:-1], sha + b"0",
            sha.upper(), b"g" + sha[1:], b"\xff" + sha[1:], b" " + sha,
            sha + b" ", sha + b"\r\n", sha + b"\n\n", sha + b"\n" + sha,
        ):
            with self.subTest(data=data):
                self.path.write_bytes(data)
                with self.assertRaises(ValueError):
                    pin.read_pin(self.path)

    def test_missing_file_or_directory(self):
        for path in (self.path, self.path.parent):
            with self.subTest(path=path), self.assertRaises(ValueError):
                pin.read_pin(path)

    def test_symlink_to_valid_pin(self):
        target = self.path.with_name("other.sha")
        target.write_bytes(self.SHA)
        try:
            self.path.symlink_to(target)
        except OSError as error:
            self.skipTest(f"symlink creation unavailable: {error}")
        with self.assertRaises(ValueError):
            pin.read_pin(self.path)

    def test_cli_reads_sibling_file_and_rejects_overrides(self):
        script = self.path.with_name("pin.py")
        shutil.copyfile(pin.__file__, script)

        def run(*args):
            return subprocess.run(
                [sys.executable, "-I", "-B", str(script), *args],
                capture_output=True, text=True, timeout=10,
            )

        self.path.write_bytes(self.SHA + b"\n")
        result = run()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, self.SHA.decode("ascii") + "\n")
        self.assertEqual(result.stderr, "")
        override = run(str(self.path))
        self.path.write_bytes(b"invalid-pin-content")
        invalid = run()
        self.path.unlink()
        missing = run()
        for result in (override, invalid, missing):
            with self.subTest(args=result.args, stderr=result.stderr):
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")
                self.assertTrue(result.stderr.strip())
                self.assertNotIn("invalid-pin-content", result.stderr)
                self.assertNotIn("Traceback", result.stderr)


class PmevPinConsumerTests(unittest.TestCase):
    def test_compose_requires_prebuilt_images(self):
        base = (ROOT / "compose.pmev.yml").read_text(encoding="utf-8")
        for service, variable in (
            ("pmev-server", "PMEV_SERVER_IMAGE"),
            ("pmev-shadow", "PMEV_SERVER_IMAGE"),
            ("operator-local", "PMEV_WORKER_IMAGE"),
        ):
            with self.subTest(service=service):
                block = re.search(rf"(?m)^  {service}:\n((?:    .*\n|\n)+)", base)
                self.assertIsNotNone(block)
                images = re.findall(r"(?m)^    image: (.+)$", block[1])
                self.assertEqual(len(images), 1)
                self.assertRegex(images[0], r'^("?)\$\{' + variable + r':\?[^{}]*\}\1$')
                self.assertRegex(block[1], r"(?m)^    pull_policy: never$")
        self.assertNotRegex(base, r"(?m)^    build:")
        for overlay in ("compose.pmev.small.yml", "compose.pmev.private.yml"):
            text = (ROOT / overlay).read_text(encoding="utf-8")
            self.assertNotRegex(text, r"(?m)^    (?:image|build|pull_policy):", overlay)

    def test_dockerfile_checks_and_labels_the_supplied_revision(self):
        text = (ROOT / "pmev/Dockerfile").read_text(encoding="utf-8")
        _, build, runtime = re.split(r"(?m)^FROM ", text)
        for stage in (build, runtime):
            args = re.findall(r"(?m)^ARG PMEV_REVISION(.*)$", stage)
            self.assertEqual(args, [""])
        self.assertIn('test -n "$PMEV_REVISION"', build)
        self.assertIn('test "$(cat UPSTREAM_REVISION)" = "$PMEV_REVISION"', build)
        self.assertIn('org.opencontainers.image.revision="${PMEV_REVISION}"', runtime)

    def test_fixture_archives_the_validated_pin(self):
        text = (ROOT / "pmev/prepare-test.sh").read_text(encoding="utf-8")
        self.assertNotRegex(text, r"\b[0-9a-fA-F]{40}\b")
        assignments = re.findall(r"(?m)^revision=(.+)$", text)
        self.assertEqual(assignments, ['$(python3 -B "$here/pin.py")'])
        archives = re.findall(r'(?m)^git -C "\$src" archive (.+?) \|', text)
        self.assertEqual(archives, ['--format=tar "$revision"'])
        self.assertLess(text.index("revision=$("), text.index('mkdir "$work"'))
