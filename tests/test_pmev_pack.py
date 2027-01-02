"""Offline tests for PMEV image packaging and the isolated CI job."""

import contextlib
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import unittest
from unittest.mock import patch

from pmev.staging import package


def manifest_fixture(**changes) -> dict:
    """Build a PR manifest independently of the production tag formatter."""
    manifest = {
        "schema_version": 1, "source": "ci-only",
        "daemon_commit": "a" * 40,
        "tested_checkout": "b" * 40,
        "upstream_commit": "c" * 40,
        "platform": "linux/amd64",
        "run_id": "123456",
        "run_number": "99",
        "run_attempt": "2",
        "runtime_digest": "d" * 64,
        "compatibility_digest": "e" * 64,
        "archive_sha256": "f" * 64,
        **changes,
    }
    suffix = f"{manifest['upstream_commit']}-r{manifest['run_id']}-{manifest['run_attempt']}"
    manifest.setdefault("images", [
        {"tag": f"proofmesh-daemon:pmev-server-{suffix}", "id": "sha256:" + "1" * 64},
        {"tag": f"proofmesh-local/pmev-worker:{suffix}", "id": "sha256:" + "2" * 64},
    ])
    return manifest


class ManifestTests(unittest.TestCase):
    def assert_invalid(self, value):
        with self.assertRaises(ValueError):
            package.parse_manifest(json.dumps(value).encode())

    def test_pr_head_and_push_checkout(self):
        for manifest in (manifest_fixture(), manifest_fixture(tested_checkout="a" * 40)):
            self.assertEqual(package.parse_manifest(json.dumps(manifest).encode()), manifest)

    def test_json_and_exact_fields(self):
        manifest = manifest_fixture()
        raw = json.dumps(manifest).encode()
        for bad in (b"\xff", raw[:-1], b'{"schema_version": 1, "source": "ci-only",' + raw[1:],
                    raw.replace(b'"tag":', b'"tag": "old", "tag":', 1)):
            with self.subTest(prefix=bad[:32]), self.assertRaises(ValueError):
                package.parse_manifest(bad)
        self.assert_invalid([manifest])
        self.assert_invalid({**manifest, "extra": None})
        for key in manifest:
            with self.subTest(missing=key):
                self.assert_invalid({k: v for k, v in manifest.items() if k != key})

    def test_field_formats_even_when_tags_agree(self):
        cases = {
            ("schema_version",): (True, 1.0, "1", 2),
            ("source",): (None, True, "other", "dev-push"),
            ("platform",): (None, "linux/arm64", "linux/amd64\n"),
            ("daemon_commit", "tested_checkout", "upstream_commit"):
                (None, "A" * 40, "a" * 39, "g" * 40, "a" * 40 + "\n"),
            ("runtime_digest", "compatibility_digest", "archive_sha256"):
                (42, "A" * 64, "a" * 63, "g" * 64, "a" * 65),
            ("run_id", "run_number", "run_attempt"):
                (1, True, "0", "01", "-1", "1.0", "1\n", "1\u0662"),
        }
        for keys, values in cases.items():
            for key in keys:
                for value in values:
                    with self.subTest(field=key, value=value):
                        self.assert_invalid(manifest_fixture(**{key: value}))

    def test_image_pair_and_provenance(self):
        self.assert_invalid(manifest_fixture(run_id="9" * 20))
        manifest = manifest_fixture()
        server, worker = manifest["images"]
        for images in (None, {}, [server], [worker, server], [server, worker, worker],
                       [server, None], [server, {**worker, "extra": 1}],
                       [server, {**worker, "id": server["id"]}]):
            with self.subTest(images=images):
                self.assert_invalid({**manifest, "images": images})
        for index, image in enumerate(manifest["images"]):
            tag = image["tag"]
            for bad in ({"id": image["id"]}, {"tag": tag}, {**image, "id": 1},
                        {**image, "id": "sha256:" + "A" * 64}, {**image, "id": "a" * 64},
                        {**image, "tag": None}, {**image, "tag": tag.split("-r123456")[0]},
                        {**image, "tag": "other/" + tag},
                        {**image, "tag": tag.replace("c" * 40, "a" * 40)},
                        {**image, "tag": tag.replace("-r123456-2", "-r99-2")},
                        {**image, "tag": tag.replace("-r123456-2", "-r123456-1")}):
                with self.subTest(index=index, image=bad):
                    images = manifest["images"].copy()
                    images[index] = bad
                    self.assert_invalid({**manifest, "images": images})


def digest_inputs(daemon: Path, upstream: Path):
    docker = upstream / "deploy/docker"
    store = upstream / "crates/pmev-store/src"
    runtime = (
        daemon / "compose.pmev.yml",
        daemon / "compose.pmev.small.yml",
        daemon / "compose.pmev.private.yml",
        docker / "worker-seccomp.json",
        docker / "pmev-worker.apparmor",
    )
    compatibility = (
        store / "schema.sql",
        store / "db/migrations.rs",
        upstream / "crates/pmev-server/src/shadow/journal.rs",
    )
    for index, path in enumerate(runtime + compatibility):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(f"fixture {index}\n".encode())
    return runtime, compatibility


class PackageDigestTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.daemon = self.root / "daemon"
        self.upstream = self.root / "edge"
        self.runtime, self.compatibility = digest_inputs(self.daemon, self.upstream)

    def digests(self):
        return (
            package.runtime_digest(self.daemon, self.upstream),
            package.compatibility_digest(self.upstream),
        )

    def test_digests_ignore_checkout_location_and_unrelated_files(self):
        expected = self.digests()
        for digest in expected:
            self.assertRegex(digest, r"^[0-9a-f]{64}\Z")
        daemon, upstream = self.root / "other-daemon", self.root / "other-edge"
        digest_inputs(daemon, upstream)
        (daemon / "README.md").write_bytes(b"docs")
        (upstream / "unrelated.sql").write_bytes(b"SELECT 1;")
        self.assertEqual(package.runtime_digest(daemon, upstream), expected[0])
        self.assertEqual(package.compatibility_digest(upstream), expected[1])

    def test_each_input_affects_only_its_digest(self):
        before = self.digests()
        for index, paths in enumerate((self.runtime, self.compatibility)):
            for path in paths:
                with self.subTest(path=path):
                    data = path.read_bytes()
                    path.write_bytes(data.replace(b"fixture", b"changed"))
                    after = self.digests()
                    path.write_bytes(data)
                    self.assertNotEqual(after[index], before[index])
                    self.assertEqual(after[1 - index], before[1 - index])

    def test_nested_store_files_bind_both_name_and_content(self):
        folder = self.upstream / "crates/pmev-store/src/formal_repo"
        folder.mkdir()
        digest = package.compatibility_digest
        for name in ("schema.sql", "mod.rs"):
            with self.subTest(name=name):
                before = digest(self.upstream)
                path = folder / name
                path.write_bytes(b"original")
                added = digest(self.upstream)
                self.assertNotEqual(added, before)
                path.write_bytes(b"modified")
                changed = digest(self.upstream)
                self.assertNotEqual(changed, added)
                path.rename(folder / ("new_" + name))
                self.assertNotEqual(digest(self.upstream), changed)

    def test_missing_required_input_is_rejected(self):
        # Another SQL file cannot stand in for the required schema.
        (self.upstream / "crates/pmev-store/src/other.sql").write_bytes(b"SELECT 1;")
        for path in self.runtime + self.compatibility:
            with self.subTest(path=path):
                data = path.read_bytes()
                path.unlink()
                try:
                    with self.assertRaises(ValueError):
                        self.digests()
                finally:
                    path.write_bytes(data)


class PackageTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.daemon, self.upstream = root / "daemon", root / "upstream"
        self.directory = root / "stage"
        self.directory.mkdir()
        digest_inputs(self.daemon, self.upstream)
        self.enterContext(contextlib.chdir(self.daemon))

        self.archive = self.directory / "pmev-images.tar.gz"
        # The runtime tests separately exercise the internals of Docker save.
        self.archive.write_bytes(gzip.compress(b"test image pair"))
        self.images = manifest_fixture(upstream_commit="a" * 40, run_id="42", run_attempt="1")["images"]
        self.digest = hashlib.sha256(self.archive.read_bytes()).hexdigest()
        env = {
            "GITHUB_EVENT_NAME": "pull_request",
            "SOURCE_SHA": "c" * 40, "TESTED_CHECKOUT": "b" * 40, "GITHUB_SHA": "b" * 40,
            "GITHUB_RUN_ID": "42", "GITHUB_RUN_NUMBER": "99", "GITHUB_RUN_ATTEMPT": "1",
            "PMEV_SOURCE": str(self.upstream), "PMEV_REVISION": "a" * 40,
        }
        for role, image in zip(("SERVER", "WORKER"), self.images, strict=True):
            env[f"PMEV_{role}_IMAGE"] = image["tag"]
            env[f"PMEV_{role}_ID"] = image["id"]
        self.enterContext(patch.dict(os.environ, env, clear=True))
        self.manifest = package.create(self.directory)

    def test_create_pr_artifact(self):
        self.assertEqual(package.verify(self.directory), self.manifest)
        self.assertEqual(self.manifest, {
            "schema_version": 1, "source": "ci-only", "platform": "linux/amd64",
            "daemon_commit": "c" * 40, "tested_checkout": "b" * 40, "upstream_commit": "a" * 40,
            "run_id": "42", "run_number": "99", "run_attempt": "1",
            "images": self.images,
            "archive_sha256": self.digest,
            "runtime_digest": package.runtime_digest(self.daemon, self.upstream),
            "compatibility_digest": package.compatibility_digest(self.upstream),
        })
        manifest = (self.directory / "manifest.json").read_bytes()
        self.assertCountEqual((self.directory / "SHA256SUMS").read_bytes().splitlines(), [
            f"{self.digest}  pmev-images.tar.gz".encode(),
            f"{hashlib.sha256(manifest).hexdigest()}  manifest.json".encode(),
        ])

    def test_create_push_artifact(self):
        stage = self.directory.with_name("push")
        stage.mkdir()
        (stage / self.archive.name).write_bytes(self.archive.read_bytes())
        os.environ.update(GITHUB_EVENT_NAME="push", SOURCE_SHA=os.environ["GITHUB_SHA"])
        self.assertEqual(package.create(stage), {**self.manifest, "daemon_commit": "b" * 40})

    def test_only_official_protected_dev_push_is_eligible(self):
        official = dict(GITHUB_EVENT_NAME="push", SOURCE_SHA=os.environ["GITHUB_SHA"],
                        GITHUB_REPOSITORY="ProofMesh-org/proofmesh-daemon",
                        GITHUB_REF="refs/heads/dev", GITHUB_REF_PROTECTED="true")
        for n, change in enumerate(({}, {"GITHUB_REF": "refs/heads/main"},
                                    {"GITHUB_REF_PROTECTED": "false"}, {"GITHUB_EVENT_NAME": "pull_request"},
                                    {"GITHUB_REPOSITORY": "fork/proofmesh-daemon"})):
            stage = self.directory.with_name(f"job-{n}")
            stage.mkdir()
            (stage / self.archive.name).write_bytes(self.archive.read_bytes())
            with patch.dict(os.environ, official | change):
                self.assertEqual(package.create(stage)["source"], "ci-only" if change else "dev-push")

    def test_reject_changed_checkout_or_attempt(self):
        stage = self.directory.with_name("invalid")
        stage.mkdir()
        archive = stage / self.archive.name
        archive.write_bytes(self.archive.read_bytes())
        for change in ({"GITHUB_EVENT_NAME": "push"}, {"GITHUB_SHA": "c" * 40},
                       {"GITHUB_RUN_ATTEMPT": "2"}, {"PMEV_REVISION": "d" * 40}):
            with self.subTest(change=change), patch.dict(os.environ, change):
                with self.assertRaises(ValueError):
                    package.create(stage)
                self.assertEqual(list(stage.iterdir()), [archive])

    def test_create_refuses_stale_directory(self):
        with self.assertRaises(ValueError):
            package.create(self.directory)
        self.assertEqual(package.verify(self.directory), self.manifest)

    def test_interrupted_package_cannot_be_verified_or_reused(self):
        stage = self.directory.with_name("interrupted")
        stage.mkdir()
        (stage / self.archive.name).write_bytes(self.archive.read_bytes())
        with patch.object(package, "checksum_bytes", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                package.create(stage)
        for operation in (package.verify, package.create):
            with self.subTest(operation=operation.__name__), self.assertRaises(ValueError):
                operation(stage)

    def _reject_package(self):
        with self.assertRaises(ValueError):
            package.verify(self.directory)

    def test_verify_returns_manifest(self):
        manifest = (self.directory / "manifest.json").read_bytes()
        self.assertEqual(package.verify(self.directory), json.loads(manifest))

    def test_verify_requires_three_regular_files(self):
        for name in ("manifest.json", "SHA256SUMS", "pmev-images.tar.gz"):
            path = self.directory / name
            data = path.read_bytes()
            path.unlink()
            with self.subTest(missing=name):
                self._reject_package()
            path.mkdir()
            with self.subTest(directory=name):
                self._reject_package()
            path.rmdir()
            path.write_bytes(data)

    def test_verify_rejects_extra_entries(self):
        extra = self.directory / "compose.pmev.yml"
        extra.touch()
        self._reject_package()
        extra.unlink()
        (self.directory / ".cache").mkdir()
        self._reject_package()

    def test_verify_rejects_links_and_invalid_sizes(self):
        # Avoid creating privileged Windows links or allocating a 512 MiB file.
        real_lstat = Path.lstat
        for name, field, value in (
            ("manifest.json", stat.ST_MODE, stat.S_IFLNK | 0o777),
            ("SHA256SUMS", stat.ST_NLINK, 2),
            ("manifest.json", stat.ST_SIZE, 16385),
            ("SHA256SUMS", stat.ST_SIZE, 1025),
            ("pmev-images.tar.gz", stat.ST_SIZE, 0),
            ("pmev-images.tar.gz", stat.ST_SIZE, (512 << 20) + 1),
            # Even a smaller image can overflow the padded transport tar.
            ("pmev-images.tar.gz", stat.ST_SIZE, (512 << 20) - 1024),
        ):
            def altered_lstat(path):
                info = real_lstat(path)
                if path != self.directory / name:
                    return info
                fields = list(info)
                fields[field] = value
                return os.stat_result(fields)

            with self.subTest(name=name, field=field, value=value), patch.object(
                Path, "lstat", altered_lstat
            ):
                self._reject_package()

    def test_transport_limit_includes_headers_and_padding(self):
        # send.sh uses one 512-byte block per record and two end blocks.
        size = 1024
        for entry in self.directory.iterdir():
            body = entry.stat().st_size
            size += 512 + body + (-body % 512)
        with patch.object(package, "MAX_BYTES", size):
            self.assertEqual(package.verify(self.directory), self.manifest)
        with patch.object(package, "MAX_BYTES", size - 1):
            self._reject_package()

    def test_verify_checks_exact_sum_coverage(self):
        sums = self.directory / "SHA256SUMS"
        first, second = sums.read_bytes().splitlines(keepends=True)
        original = first + second

        def wrong_digest(line):
            return (b"1" if line.startswith(b"0") else b"0") + line[1:]

        for case, data in {
            "missing first": second,
            "missing second": first,
            "duplicate": original + first,
            "extra": original + b"0" * 64 + b"  compose.pmev.yml\n",
            "noncanonical name": original.replace(b"manifest.json", b"./manifest.json"),
            "wrong first": wrong_digest(first) + second,
            "wrong second": first + wrong_digest(second),
        }.items():
            with self.subTest(case=case):
                sums.write_bytes(data)
                self._reject_package()

    def test_verify_rejects_changed_manifest_bytes(self):
        with (self.directory / "manifest.json").open("ab") as stream:
            stream.write(b" ")
        self._reject_package()

    def test_verify_rejects_corrupt_archive(self):
        with (self.directory / "pmev-images.tar.gz").open("ab") as stream:
            stream.write(b"corrupt")
        self._reject_package()

    def test_verify_cross_checks_archive_against_manifest(self):
        path = self.directory / "manifest.json"
        original = path.read_bytes()
        digest = json.loads(original)["archive_sha256"].encode()
        other = b"0" * 64 if digest != b"0" * 64 else b"1" * 64
        changed = original.replace(digest, other)
        path.write_bytes(changed)
        sums = self.directory / "SHA256SUMS"
        sums.write_bytes(sums.read_bytes().replace(
            hashlib.sha256(original).hexdigest().encode(),
            hashlib.sha256(changed).hexdigest().encode(),
        ))
        self._reject_package()


class PmevPipelineTests(unittest.TestCase):
    @staticmethod
    def source(relative):
        path = Path(__file__).resolve().parents[1] / relative
        text = path.read_text(encoding="utf-8").replace("\\\n", " ")
        return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))

    def test_only_upload_after_smoke_reload_and_rehearsal(self):
        workflow = self.source(".github/workflows/ci.yml")
        # Keep unrelated image builds and the separate deployment job out of scope.
        job, = re.findall(r"(?ms)^  pmev:\n(.*?)(?=^  \S|\Z)", workflow)
        phases = (
            "pmev/pin.py", "is-ancestor \"$PMEV_REVISION\" refs/remotes/origin/dev", "bash pmev/build-image.sh",
            "pmev/prepare-test.sh", "pmev/smoke.sh", "ls-files --others -- crates/pmev-store/src",
            "docker save", "pmev.staging.package create", "docker image rm", "docker load",
            "tests/pmev_rehearse.py", "pmev.staging.package verify", "actions/upload-artifact@",
        )
        for phase in phases:
            self.assertEqual(job.count(phase), 1, phase)
        self.assertEqual(sorted(phases, key=job.index), list(phases))
        self.assertNotRegex(job, r"\bdocker\s+(?:buildx\s+)?build\b|continue-on-error:\s*true")
        self.assertIn("github.event.pull_request.head.sha || github.sha", job)
        self.assertIn("artifact_id: ${{ steps.upload.outputs.artifact-id }}", job)
        self.assertIn("artifact_digest: ${{ steps.upload.outputs.artifact-digest }}", job)
        upload = re.split(r"(?m)^      - ", job)[-1]
        self.assertNotRegex(upload, r"(?m)^ +if:")
        self.assertIn("actions/upload-artifact@", upload)
        fields = {line.strip() for line in upload.splitlines()}
        for field in ("id: upload", "if-no-files-found: error", "compression-level: 0",
                      "name: pmev-docker-images-${{ github.run_id }}-${{ github.run_attempt }}",
                      "path: ${{ runner.temp }}/pmev-image-artifact/", "retention-days: 7"):
            self.assertIn(field, fields)

    def test_both_images_built_once_from_one_archive(self):
        build = self.source("pmev/build-image.sh")
        self.assertEqual(len(re.findall(r"(?m)^git .*?\barchive\b", build)), 1)
        self.assertIn("org.opencontainers.image.revision=", build)
        commands = re.findall(r'(?m)^ *(?:"\$\{build\[@\]\}"|docker (?:buildx )?build) .+', build)
        self.assertEqual(len(commands), 2)
        for command, role in zip(commands, ("server", "worker")):
            self.assertIn(f'--tag "${role}"', command)
            self.assertTrue(command.rstrip().endswith('"$stage"'), command)
        # A failed second build must not rotate either stable manual tag.
        self.assertLess(build.index('worker_id=$(image_id "$worker")'), build.index("docker image tag"))

    def test_smoke_reuses_local_images(self):
        compose = self.source("compose.pmev.yml")
        self.assertNotRegex(compose, r"(?m)^ +build:")
        self.assertEqual(compose.count("pull_policy: never"), 3)
        smoke = self.source("pmev/smoke.sh")
        self.assertNotRegex(smoke, r"build-image\.sh|(?<!\S)(?:build|--build)(?=\s|$|=)")
        starts = re.findall(r"\b(?:up|run) +.*(?:pmev-server|pmev-shadow|operator-local).*", smoke)
        self.assertTrue(any("pmev-server" in line for line in starts))
        self.assertTrue(any("pmev-shadow" in line for line in starts))
        self.assertTrue(any("operator-local" in line for line in starts))
        for line in starts:
            self.assertRegex(line, r"--pull(?:=| +)never\b")
            if line.startswith("up "):
                self.assertIn("--no-build", line)
        self.assertIn("{{.Image}}", smoke)
        for role in ("SERVER", "WORKER"):
            self.assertRegex(smoke, rf'(?m)^\s*check_image .*\$PMEV_{role}_ID\b')
