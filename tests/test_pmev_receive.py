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
            "schema_version": 1, "source": "dev-push", "platform": "linux/amd64", "daemon_commit": self.sha,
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

    def test_reject_ci_only_artifact_even_if_both_commits_match(self):
        self.manifest["source"] = "ci-only"
        with self.assertRaisesRegex(ValueError, "identity"):
            self.unpack(self.bundle())

    def test_default_closed_and_wrong_host(self):
        site = self.root / "site.json"
        config = dict(hostname="isolated", environment="staging", project="pmev-test", site_host="stage.invalid",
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

    def test_site_health_uses_only_local_tls_and_no_credentials(self):
        config = {"site_host": "stage.invalid"}
        ok = ["a" * 40 + "\n200", json.dumps({"commit": self.sha}) + "\n200", "\n401"]
        with patch.object(receive.runtime, "_run", side_effect=ok) as curl:
            self.assertEqual(receive.guard_site(config, {}), ("a" * 40, self.sha))
            for call in curl.call_args_list:
                cmd = call.args[0]
                self.assertEqual(cmd[:2], ["curl", "--disable"])
                self.assertEqual(cmd[cmd.index("--resolve") + 1], "stage.invalid:443:127.0.0.1")
                self.assertEqual(cmd[cmd.index("--noproxy") + 1], "*")
                self.assertNotIn("--location", cmd)
                self.assertNotIn("--insecure", cmd)
                self.assertNotIn("Authorization", " ".join(cmd))
        for index, bad in ((0, "unavailable\n503"), (0, "bad\n200"), (1, "{}\n301"), (2, "\n200")):
            replies = ok.copy()
            replies[index] = bad
            with patch.object(receive.runtime, "_run", side_effect=replies), self.assertRaises(ValueError):
                receive.guard_site(config, {})

    def test_site_drift_during_switch_is_a_failure(self):
        stack = receive.SiteStack([], {}, {})
        with patch.object(receive.runtime.Stack, "verify"), patch.object(
            receive, "guard_site", side_effect=[("old", "fixed"), ("changed", "fixed")]
        ):
            stack.verify({})
            with self.assertRaisesRegex(ValueError, "unrelated service"):
                stack.verify({})

    def test_host_rolls_back_after_local_site_reports_503(self):
        from argparse import Namespace
        from types import SimpleNamespace
        from unittest.mock import Mock

        site = {"project": "test", "site_host": "stage.invalid",
                "pmev_dir": str(self.root), "policy_root": str(self.root)}
        shared = self.root / "deployment.lock"
        shared.touch()
        state = self.root / "state"
        state.mkdir()
        old = dict(self.manifest, run_number="6", run_id="900")
        old["images"] = [dict(i, tag=i["tag"].replace("-r901-", "-r900-")) for i in self.manifest["images"]]
        old["archive_sha256"] = "0" * 64
        data = self.bundle()
        args = Namespace(adopt=None, recover=False)
        enter = self.enterContext
        enter(patch.object(receive, "STATE", state))
        enter(patch.object(receive, "SHARED_LOCK", shared))
        enter(patch.object(receive, "site_settings", return_value=site))
        enter(patch.object(receive.os, "geteuid", return_value=0))
        enter(patch.object(receive.signal, "signal"))
        enter(patch.object(receive.signal, "alarm"))
        enter(patch.dict(os.environ, {"SSH_ORIGINAL_COMMAND": self.header(data)}))
        enter(patch.object(receive.package, "runtime_digest", return_value="a" * 64))
        enter(patch.object(receive.runtime.Stack, "preflight"))
        enter(patch.object(receive.runtime.Stack, "verify"))
        enter(patch.object(receive.runtime.Stack, "prepare_recovery"))
        switch = enter(patch.object(receive.runtime.Stack, "apply"))
        load = enter(patch.object(receive.runtime, "load_images"))
        success = ["c" * 40 + "\n200", json.dumps({"commit": self.sha}) + "\n200", "\n401"]
        bad = ["error\n503", success[1], success[2]]
        enter(patch.object(receive.runtime, "_run", side_effect=success + bad + success))

        def attempt():
            with patch.object(receive.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(data))):
                return receive.run(args)

        with self.assertRaises(FileNotFoundError):
            attempt()
        load.assert_not_called()
        self.assertEqual(receive.transaction.adopt(state, old, Mock()), 0)
        with receive.exclusive(shared), self.assertRaises(BlockingIOError):
            attempt()
        load.assert_not_called()
        self.assertEqual(attempt(), 20)
        self.assertEqual([c.args[0] for c in switch.call_args_list], [self.manifest, old])
        self.assertEqual(receive.transaction.current(state), old)
        self.assertEqual(attempt(), 10)
        load.assert_called_once()
