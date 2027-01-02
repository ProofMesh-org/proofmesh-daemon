"""Exercise the CI sender and host receiver without network access or Docker."""
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

if sys.platform == "linux":
    from pmev.pin import read_pin
    from pmev.staging import package, receive


@unittest.skipUnless(sys.platform == "linux", "Linux staging tooling")
class ReceiverTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.artifact = self.root / "bundle"
        self.artifact.mkdir()
        self.pin = read_pin()
        self.sha = "b" * 40
        self.manifest = {
            "schema_version": 1, "platform": "linux/amd64", "daemon_commit": self.sha,
            "tested_checkout": self.sha, "upstream_commit": self.pin, "run_id": "901",
            "run_number": "7", "run_attempt": "1", "runtime_digest": "a" * 64,
            "compatibility_digest": "b" * 64, "images": [
                {"tag": f"proofmesh-daemon:pmev-server-{self.pin}-r901-1", "id": "sha256:" + "1" * 64},
                {"tag": f"proofmesh-local/pmev-worker:{self.pin}-r901-1", "id": "sha256:" + "2" * 64},
            ],
        }

    def bundle(self, size=530):
        payload = b"A" * size
        digest = hashlib.sha256(payload).hexdigest()
        self.manifest["archive_sha256"] = digest
        data = json.dumps(self.manifest).encode()
        (self.artifact / "manifest.json").write_bytes(data)
        (self.artifact / "pmev-images.tar.gz").write_bytes(payload)
        (self.artifact / "SHA256SUMS").write_bytes(package.checksum_bytes(data, digest))
        return subprocess.check_output(
            ["tar", "--format=ustar", "--blocking-factor=1", "-cf", "-", *receive.FILES],
            cwd=self.artifact,
        )

    def header(self, data):
        return f"pmev-docker-v1 {self.sha} 901 7 1 {len(data)} {hashlib.sha256(data).hexdigest()}"

    def unpack(self, data, header=None):
        with tempfile.TemporaryDirectory(dir=self.root) as folder:
            return receive.unpack(io.BytesIO(data), header or self.header(data), Path(folder))

    def test_padding_boundaries(self):
        for size in (1, 511, 512, 513, 6656, 10240, 10241):
            self.assertEqual(self.unpack(self.bundle(size)), self.manifest)

    def test_reject_transport_errors_and_wrong_run(self):
        data = self.bundle()
        cmd = self.header(data)
        for body, header in (
            (data[:-1], cmd), (data + b"x", cmd), (data[1:] + b"x", cmd),
            (data, cmd.replace(self.sha, "c" * 40)), (data, cmd.replace("901", "900")),
            (data, cmd.replace(" 7 ", " 6 ")), (data, cmd.replace(" 1 ", " 2 ")),
            (data, cmd + " extra"), (data, "hello"), (data + data, None),
            (data[:-1] + b"x", None), (data[:-1024], None),
        ):
            with self.subTest(header=header, length=len(body)), self.assertRaises(ValueError):
                self.unpack(body, header)

    def test_default_closed_and_wrong_host(self):
        site = self.root / "site.json"
        config = dict(hostname="isolated", environment="staging", project="pmev-test",
                      pmev_dir=str(self.root), policy_root=str(self.root))
        real_stat = Path.stat

        def stat(path, **kwargs):
            result = real_stat(path, **kwargs)
            if path == site:
                values = list(result)
                values[4] = 0  # owner returned by stat
                return os.stat_result(values)
            return result

        with patch.object(Path, "stat", stat), patch.object(receive.socket, "gethostname", return_value="isolated"):
            for change in ({}, {"enabled": False}, {"enabled": "true"}, {"enabled": True, "hostname": "other"},
                           {"enabled": True, "environment": "production"}):
                site.write_text(json.dumps({**config, **change}))
                site.chmod(0o600)
                with self.assertRaises((KeyError, ValueError)):
                    receive.site_settings(site, automatic=True)
            config["enabled"] = True
            site.write_text(json.dumps(config))
            self.assertEqual(receive.site_settings(site, automatic=True), config)

    def test_sender_to_receiver_with_local_command_doubles(self):
        self.bundle()
        commands = self.root / "bin"
        commands.mkdir()
        for tool in ("python3", "tar", "sha256sum", "head", "stat", "timeout", "mktemp", "rm", "tr", "cat", "cmp"):
            (commands / tool).symlink_to(shutil.which(tool))
        for name, script in {"gh": 'echo "$GITHUB_SHA"',
                             "ssh": 'printf "%s" "${!#}" > command.txt; cat > payload.tar; line=${!#}; echo "Docker staging verified ${line##* }"'}.items():
            tool = commands / name
            tool.write_text("#!/bin/bash\nset -eu\n" + script + "\n")
            tool.chmod(0o700)
        root = Path(__file__).resolve().parents[1]
        (self.root / "pmev").symlink_to(root / "pmev", target_is_directory=True)
        env = dict(PATH=str(commands), RUNNER_TEMP=str(self.root), GH_TOKEN="test-only",
                   GITHUB_REPOSITORY="ProofMesh-org/proofmesh-daemon", GITHUB_EVENT_NAME="push",
                   GITHUB_REF="refs/heads/dev", GITHUB_SHA=self.sha, GITHUB_RUN_ID="901",
                   GITHUB_RUN_NUMBER="7", GITHUB_RUN_ATTEMPT="1", PMEV_DOCKER_STAGING_USER="ci",
                   PMEV_DOCKER_STAGING_HOST="stage.invalid", PMEV_DOCKER_STAGING_PORT="22",
                   PMEV_DOCKER_STAGING_SSH_KEY="synthetic", PMEV_DOCKER_STAGING_SSH_KNOWN_HOSTS="synthetic")
        subprocess.run(["/bin/bash", "pmev/staging/send.sh", self.artifact],
                       cwd=self.root, env=env, check=True, capture_output=True)
        self.assertEqual(self.unpack((self.root / "payload.tar").read_bytes(),
                                     (self.root / "command.txt").read_text()), self.manifest)
        self.assertEqual(list(self.root.glob("pmev-send.*")), [])
