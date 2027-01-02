"""Offline tests of the PMEV Docker sender, import and host orchestration."""

import gzip
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import MagicMock, Mock, call, patch

from pmev.pin import read_pin
from pmev.staging import runtime


class RunnerTests(unittest.TestCase):
    def test_interrupted_docker_command_reports_unknown_completion(self):
        proc = MagicMock()
        proc.__enter__.return_value = proc
        proc.communicate.return_value = (b"private output", None)
        with patch.object(runtime.subprocess, "Popen", return_value=proc):
            for status in (-9, -15, 124, 129, 130, 137, 143, 1):
                proc.returncode = status
                expected = RuntimeError if status == 1 else TimeoutError
                with self.subTest(status=status), self.assertRaises(expected) as err:
                    runtime._run(["private command"], {})
                self.assertNotIn("private", str(err.exception))


class StackSwitchTests(unittest.TestCase):
    def setUp(self):
        prefix = ["docker", "compose", "-p", "sample", "--env-file", "/dev/null",
                  "-f", "/base.yml", "-f", "/small.yml", "-f", "/private.yml"]
        self.base = {"PATH": "/bin", "PMEV_DIR": "/run/sample", "PMEV_SOURCE": "/edge",
                     "PMEV_SERVER_IMAGE": "old-server", "PMEV_WORKER_IMAGE": "old-worker",
                     "PMEV_REVISION": "0" * 40}
        rev = "a" * 40
        server = f"proofmesh-daemon:pmev-server-{rev}-r42-1"
        worker = f"proofmesh-local/pmev-worker:{rev}-r42-1"
        self.release = {"upstream_commit": rev, "images": [
            {"tag": server, "id": "sha256:" + "1" * 64},
            {"tag": worker, "id": "sha256:" + "2" * 64},
        ]}
        env = dict(self.base, PMEV_SERVER_IMAGE=server, PMEV_WORKER_IMAGE=worker, PMEV_REVISION=rev)
        self.stack = runtime.Stack(prefix.copy(), self.base.copy())
        self.events = Mock()
        self.enterContext(patch.object(runtime, "_run", self.events.run))
        self.enterContext(patch.object(runtime.health, "check", self.events.check))

        up = prefix + ["up", "-d", "--no-deps", "--no-build", "--pull", "never",
                       "--force-recreate", "--wait", "--wait-timeout", "180"]
        self.switch = [
            call.run(prefix + ["stop", "--timeout", "60", "pmev-shadow"], env, timeout=120),
            call.run(prefix + ["rm", "--force", "pmev-shadow"], env, timeout=60),
            call.run(prefix + ["stop", "--timeout", "960", "pmev-server"], env, timeout=1020),
            call.run(prefix + ["rm", "--force", "pmev-server"], env, timeout=60),
            call.run(up + ["pmev-server"], env, timeout=240),
            call.check(prefix, env, self.release, server_only=True),
            call.run(up + ["pmev-shadow"], env, timeout=240),
        ]
        self.full_check = call.check(prefix, env, self.release)

    def test_apply_recreates_only_the_pair_and_preserves_base_environment(self):
        self.stack.apply(self.release)
        self.assertEqual(self.events.mock_calls, self.switch)
        self.assertEqual(self.stack.env, self.base)

    def test_failed_server_check_prevents_shadow_start(self):
        self.events.check.side_effect = RuntimeError("server unavailable")
        with self.assertRaises(RuntimeError):
            self.stack.apply(self.release)
        self.assertEqual(self.events.mock_calls, self.switch[:-1])

    def test_command_timeout_aborts_immediately(self):
        before = 0
        for index, event in enumerate(self.switch):
            if event[0] != "run":
                continue
            with self.subTest(command=event):
                self.events.reset_mock()
                self.events.run.side_effect = [""] * before + [TimeoutError("timeout")]
                with self.assertRaises(TimeoutError):
                    self.stack.apply(self.release)
                self.assertEqual(self.events.mock_calls, self.switch[:index + 1])
            before += 1

    def test_verify_checks_both_services_and_propagates_failure_without_switching(self):
        self.events.check.side_effect = RuntimeError("shadow unavailable")
        with self.assertRaises(RuntimeError):
            self.stack.verify(self.release)
        self.assertEqual(self.events.mock_calls, [self.full_check])


class PreflightTests(unittest.TestCase):
    def setUp(self):
        self.compose = ["docker", "compose", "--env-file", "/dev/null", "-p", "test",
                        "-f", "/fixture/compose.yml"]
        self.stack = runtime.Stack(self.compose, {"PMEV_DIR": "/fixture/run",
                                                  "PMEV_SOURCE": "/fixture/edge"})
        self.current, self.candidate = [
            {"upstream_commit": r * 40, "images": [
                {"tag": f"proofmesh-daemon:pmev-server-{r * 40}-r{r}-1", "id": "sha256:" + r * 64},
                {"tag": f"proofmesh-local/pmev-worker:{r * 40}-r{r}-1", "id": "sha256:" + w * 64},
            ]} for r, w in ("12", "34")
        ]
        self.config = {"name": "test", "services": {}, "volumes": {}, "networks": {
            "pmev-l1": {"name": "test_pmev-l1", "driver": "bridge"}}}
        self.live = {"Name": "test_pmev-l1", "Driver": "bridge", "Id": "d" * 64,
                     "Internal": False, "Containers": {"a" * 64: {}},
                     "Labels": {"com.docker.compose.project": "test",
                                "com.docker.compose.network": "pmev-l1"},
                     "IPAM": {"Config": [{"Subnet": "172.30.87.0/29", "Gateway": "172.30.87.1"}]}}
        self.volumes, self.containers = {}, {}
        for service, cid in (("pmev-server", "a" * 64), ("pmev-shadow", "b" * 64)):
            key, target = service + "-state", "/var/lib/" + service
            volume = "test_" + key
            self.config["volumes"][key] = {"name": volume}
            role = service.removeprefix("pmev-")
            self.config["services"][service] = {"command": [role], "pull_policy": "never", "volumes": [
                {"type": "volume", "source": key, "target": target}]}
            self.volumes[volume] = {"Name": volume, "Driver": "local", "Labels": {
                "com.docker.compose.project": "test", "com.docker.compose.volume": key}}
            self.containers[service] = {
                "Id": cid, "Name": f"/test-{service}-1", "Image": self.current["images"][0]["id"],
                "Config": {"Cmd": [role], "Image": self.current["images"][0]["tag"], "Labels": {
                    "com.docker.compose.project": "test", "com.docker.compose.service": service,
                    "com.docker.compose.oneoff": "False"}},
                "State": {"Running": True, "Status": "running"},
                "Mounts": [{"Type": "volume", "Name": volume, "Destination": target, "RW": True}],
            }
        server, shadow = self.containers.values()
        self.config["services"]["pmev-server"]["networks"] = {"pmev-l1": {"ipv4_address": "172.30.87.2"}}
        self.config["services"]["pmev-shadow"]["network_mode"] = "service:pmev-server"
        server["NetworkSettings"] = {"Networks": {"test_pmev-l1": {
            "IPAddress": "172.30.87.2", "NetworkID": self.live["Id"]}}}
        server["HostConfig"] = {"NetworkMode": "test_pmev-l1"}
        shadow["NetworkSettings"] = {"Networks": {}}
        shadow["HostConfig"] = {"NetworkMode": "container:" + server["Id"]}
        self.modes = {c["Id"]: c["HostConfig"]["NetworkMode"] for c in self.containers.values()}
        self.modes["c" * 64] = "host"
        self.checked_images = set()
        self.enterContext(patch.object(runtime, "_run", side_effect=self._docker))

    def _docker(self, argv, env, *, timeout=30):
        ids = [c["Id"] for c in self.containers.values()]
        if argv == [*self.compose, "config", "--format", "json"]:
            for spec in self.config["services"].values():
                spec["image"] = env["PMEV_SERVER_IMAGE"]
            return json.dumps(self.config)
        if argv == [*self.compose, "ps", "--all", "--quiet", "pmev-server", "pmev-shadow"]:
            return "\n".join(ids)
        if argv == ["docker", "container", "inspect", *ids]:
            return json.dumps(list(self.containers.values()))
        if argv[:3] == ["docker", "image", "inspect"]:
            for release in (self.current, self.candidate):
                if argv[3:] == [image["tag"] for image in release["images"]]:
                    self.checked_images.add(argv[3])
                    return json.dumps([{
                        "Id": image["id"], "RepoTags": [image["tag"]],
                        "Os": "linux", "Architecture": "amd64",
                        "Config": {"Labels": {"org.opencontainers.image.revision":
                                              release["upstream_commit"]}},
                    } for image in release["images"]])
        if argv == ["docker", "network", "inspect", "test_pmev-l1"]:
            return json.dumps([self.live])
        if argv == ["docker", "volume", "inspect", "test_pmev-server-state", "test_pmev-shadow-state"]:
            return json.dumps(list(self.volumes.values()))
        if argv == ["docker", "container", "ls", "-aq", "--no-trunc"]:
            return "\n".join(self.modes)
        if argv == ["docker", "container", "inspect", "--format",
                    "{{.Id}} {{.HostConfig.NetworkMode}}", *self.modes]:
            return "\n".join(f"{cid} {mode}" for cid, mode in self.modes.items())
        self.fail(f"unexpected preflight command {argv}")

    def test_existing_project(self):
        self.stack.preflight(self.current, self.candidate)
        self.assertEqual(self.checked_images, {release["images"][0]["tag"]
                                               for release in (self.current, self.candidate)})

    def test_drift_refused(self):
        server, shadow = self.containers.values()
        for case, target, change in (
            ("compose project", self.config, {"name": "other"}),
            ("project", server["Config"]["Labels"], {"com.docker.compose.project": "other"}),
            ("wrong image", shadow, {"Image": self.candidate["images"][0]["id"]}),
            ("volume owner", self.volumes["test_pmev-server-state"]["Labels"],
             {"com.docker.compose.project": "other"}),
            ("wrong volume", shadow["Mounts"][0], {"Name": "test_pmev-server-state"}),
            ("read only state", server["Mounts"][0], {"RW": False}),
            ("external state", self.config["volumes"]["pmev-server-state"], {"external": True}),
            ("foreign network", self.live["Labels"], {"com.docker.compose.project": "other"}),
            ("different network ID", self.live, {"Id": "e" * 64}),
            ("extra endpoint", self.live["Containers"], {"c" * 64: {}}),
            ("bridge isolation", self.live, {"Internal": True}),
            ("wrong bridge", server["NetworkSettings"], {"Networks": {}}),
            ("shadow detached", shadow["HostConfig"], {"NetworkMode": "bridge"}),
            ("extra server user", self.modes, {"c" * 64: "container:" + server["Id"][:12]}),
            ("extra shadow user", self.modes, {"c" * 64: "container:" + shadow["Name"]}),
        ):
            with self.subTest(case=case), patch.dict(target, change), self.assertRaises(RuntimeError):
                self.stack.preflight(self.current, self.candidate)

    def test_partial_recovery_needs_both_original_volumes(self):
        server = self.containers["pmev-server"]
        self.modes.pop(self.containers.pop("pmev-shadow")["Id"])
        for release in (self.current, self.candidate):
            server["Image"] = release["images"][0]["id"]
            server["Config"]["Image"] = release["images"][0]["tag"]
            for running in (True, False):
                server["State"]["Running"] = running
                self.stack.prepare_recovery(self.current, self.candidate)
        server["Image"] = "sha256:" + "f" * 64
        with self.assertRaises(RuntimeError):
            self.stack.prepare_recovery(self.current, self.candidate)
        self.containers.clear()
        with self.assertRaises(RuntimeError):
            self.stack.prepare_recovery(self.current, self.candidate)
        self.live["Containers"].clear()
        self.stack.prepare_recovery(self.current, self.candidate)
        with self.assertRaises(RuntimeError):
            self.stack.preflight(self.current, self.candidate)
        self.volumes.pop("test_pmev-shadow-state")
        with self.assertRaises(RuntimeError):
            self.stack.prepare_recovery(self.current, self.candidate)


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.archive = Path(directory.name) / "pmev-images.tar.gz"

    def save(self, *, extra_tag=False, extra_oci=False, worker_arch="amd64", mode="config"):
        """Two images sharing a layer. The Docker and OCI views name the same blobs."""
        revision = "a" * 40
        suffix = revision + "-r42-1"
        tags = ["proofmesh-daemon:pmev-server-" + suffix,
                "proofmesh-local/pmev-worker:" + suffix]
        images, entries, descriptors = [], [], []
        layer = io.BytesIO()
        with tarfile.open(fileobj=layer, mode="w") as tar:
            tar.addfile(tarfile.TarInfo("shared"))
        raw = layer.getvalue()
        layer_id = hashlib.sha256(raw).hexdigest()
        layer_path = layer_id + "/layer.tar" if mode == "classic" else "blobs/sha256/" + layer_id
        files = {layer_path: raw}
        layer_desc = {"mediaType": "application/vnd.oci.image.layer.v1.tar",
                      "digest": "sha256:" + layer_id, "size": len(raw)}

        def blob(kind, document):
            data = json.dumps(document).encode()
            digest = hashlib.sha256(data).hexdigest()
            files["blobs/sha256/" + digest] = data
            return {"mediaType": "application/vnd.oci.image." + kind + ".v1+json",
                    "digest": "sha256:" + digest, "size": len(data)}

        for tag, arch in zip(tags, ("amd64", worker_arch)):
            platform = {"os": "linux", "architecture": arch}
            config = blob("config", {
                **platform, "rootfs": {"type": "layers", "diff_ids": [layer_desc["digest"]]},
                "config": {"Cmd": [tag], "Labels": {"org.opencontainers.image.revision": revision}},
            })
            images.append({"tag": tag, "id": config["digest"]})
            config_path = config["digest"].replace("sha256:", "blobs/sha256/")
            if mode == "classic":
                name = config["digest"][7:] + ".json"
                files[name] = files.pop(config_path)
                config_path = name
            entries.append({"Config": config_path, "RepoTags": [tag], "Layers": [layer_path]})
            if mode == "classic":
                continue
            desc = blob("manifest", {"schemaVersion": 2, "config": config, "layers": [layer_desc]})
            if mode in ("index", "multiple"):
                manifests = [dict(desc, platform=platform)]
                if mode == "multiple":
                    manifests.append(dict(desc, platform=dict(platform, architecture="arm64")))
                desc = blob("index", {"schemaVersion": 2, "manifests": manifests})
            if mode in ("manifest", "index", "multiple"):
                images[-1]["id"] = desc["digest"]
            name = tag if "/" in tag else "library/" + tag
            descriptors.append({**desc, "annotations": {
                "io.containerd.image.name": "docker.io/" + name,
                "org.opencontainers.image.ref.name": tag.split(":")[1],
            }})

        if extra_tag:
            entries[1]["RepoTags"].append("proofmesh-local/pmev-worker:other")
        if extra_oci:
            descriptors.append({**descriptors[1], "annotations": {
                "io.containerd.image.name": "docker.io/proofmesh-local/pmev-worker:other",
                "org.opencontainers.image.ref.name": "other",
            }})
        if mode != "oci":
            files["manifest.json"] = json.dumps(entries).encode()
            files["repositories"] = json.dumps({t.split(":")[0]: {t.split(":")[1]: layer_id}
                                                for t in tags}).encode()
        if mode != "classic":
            files["oci-layout"] = b'{"imageLayoutVersion":"1.0.0"}'
            files["index.json"] = json.dumps({"schemaVersion": 2, "manifests": descriptors}).encode()
        with tarfile.open(self.archive, "w:gz") as archive:
            for name, data in files.items():
                member = tarfile.TarInfo(name)
                member.size = len(data)
                archive.addfile(member, io.BytesIO(data))
        return {"platform": "linux/amd64", "images": images, "upstream_commit": revision}

    def test_valid_docker_and_oci_metadata(self):
        for mode in ("classic", "config", "manifest", "index", "oci"):
            with self.subTest(mode=mode):
                runtime._check_archive(self.archive, self.save(mode=mode))

    def test_reject_duplicate_metadata_and_incomplete_or_dirty_padding(self):
        with self.assertRaises(ValueError):
            runtime._archive_json({"manifest.json": b'{"a": 1, "a": 2}'}, "manifest.json")
        manifest = self.save()
        raw = gzip.decompress(self.archive.read_bytes())
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as tar:
            last = tar.getmembers()[-1]
            end = last.offset_data + ((last.size + 511) // 512) * 512
        for tail in (bytes(512), bytes(1024) + b"extra"):
            self.archive.write_bytes(gzip.compress(raw[:end] + tail))
            with self.assertRaises(RuntimeError):
                runtime._check_archive(self.archive, manifest)

    def test_reject_multiple_platforms(self):
        with self.assertRaises(RuntimeError):
            runtime._check_archive(self.archive, self.save(mode="multiple"))

    def test_reject_extra_tags_in_either_manifest(self):
        for field in ("extra_tag", "extra_oci"):
            with self.subTest(field=field):
                manifest = self.save(**{field: True})
                with self.assertRaises(RuntimeError):
                    runtime._check_archive(self.archive, manifest)

    def test_reject_wrong_worker_id(self):
        manifest = self.save()
        manifest["images"][1]["id"] = "sha256:" + "b" * 64
        with self.assertRaises(RuntimeError):
            runtime._check_archive(self.archive, manifest)

    def test_reject_wrong_worker_platform_even_with_matching_id(self):
        manifest = self.save(worker_arch="arm64")
        with self.assertRaises(RuntimeError):
            runtime._check_archive(self.archive, manifest)


class LoadImagesTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path("verified release")
        self.archive = self.directory / "pmev-images.tar.gz"
        self.env = {"PATH": "/empty"}
        revision = "a" * 40
        self.tags = [f"proofmesh-daemon:pmev-server-{revision}-r42-1",
                     f"proofmesh-local/pmev-worker:{revision}-r42-1"]
        self.ids = ["sha256:" + digit * 64 for digit in "12"]
        self.manifest = {
            "upstream_commit": revision, "platform": "linux/amd64",
            "images": [{"tag": tag, "id": ident} for tag, ident in zip(self.tags, self.ids)],
        }
        self.inspected = [
            {"Id": image["id"], "RepoTags": [image["tag"]], "Os": "linux",
             "Architecture": "amd64",
             "Config": {"Labels": {"org.opencontainers.image.revision": revision}}}
            for image in self.manifest["images"]
        ]
        self.verify = self.enterContext(patch.object(runtime.package, "verify",
                                                     return_value=self.manifest))
        self.check = self.enterContext(patch.object(runtime, "_check_archive"))
        self.listings = {}
        self.commands = []
        self.enterContext(patch.object(runtime, "_run", self.fake_run))

    def fake_run(self, argv, env, *, timeout=30):
        self.verify.assert_called_once_with(self.directory)
        self.check.assert_called_once_with(self.archive, self.manifest)
        self.assertEqual(env, self.env)
        self.assertGreater(timeout, 0)
        self.assertEqual(argv[:2], ["docker", "image"])
        self.commands.append(argv[2])
        if argv[2] == "ls":
            tag = argv[-1].removeprefix("reference=")
            self.assertIn(tag, self.tags)
            self.assertEqual(argv[3:], ["--no-trunc", "--quiet", "--filter", f"reference={tag}"])
            result = self.listings.get(tag, "")
            if isinstance(result, Exception):
                raise result
            return result
        if argv[2] == "load":
            self.assertEqual(argv[3:], ["--input", str(self.archive)])
            return ""
        self.assertEqual(argv[2:], ["inspect", *self.tags])
        return json.dumps(self.inspected)

    def load(self):
        runtime.load_images(self.directory, self.manifest, self.env)

    def test_changed_manifest_or_rejected_archive_never_reaches_docker(self):
        self.verify.return_value = {**self.manifest, "upstream_commit": "b" * 40}
        with self.assertRaises(RuntimeError):
            self.load()
        self.check.assert_not_called()
        self.verify.return_value = self.manifest
        self.check.side_effect = ValueError("unexpected archive tag")
        with self.assertRaises(ValueError):
            self.load()
        self.assertEqual(self.commands, [])

    def test_missing_server_does_not_override_worker_tag_conflict(self):
        self.listings[self.tags[1]] = self.ids[0] + "\n"
        with self.assertRaises(RuntimeError):
            self.load()
        self.assertEqual(self.commands, ["ls", "ls"])

    def test_failed_lookup_is_never_treated_as_missing(self):
        self.listings[self.tags[1]] = RuntimeError("Docker unavailable")
        with self.assertRaises(RuntimeError):
            self.load()
        self.assertEqual(self.commands, ["ls", "ls"])

    def test_worker_id_drift_after_load_is_rejected(self):
        self.inspected[1]["Id"] = self.ids[0]
        with self.assertRaises(RuntimeError):
            self.load()
        self.assertEqual(self.commands, ["ls", "ls", "load", "inspect"])

    def test_imports_only_verified_archive_once_and_inspects_both(self):
        self.listings[self.tags[0]] = self.ids[0] + "\n"
        self.load()
        self.assertEqual(self.commands, ["ls", "ls", "load", "inspect"])

    def test_existing_pair_is_rechecked_without_loading(self):
        self.listings = dict(zip(self.tags, self.ids))
        self.inspected[0]["Architecture"] = "arm64"
        with self.assertRaises(RuntimeError):
            self.load()
        self.assertEqual(self.commands, ["ls", "ls", "inspect"])

    def test_existing_pair_same_ids_has_no_side_effects(self):
        self.listings = dict(zip(self.tags, self.ids))
        self.load()
        self.assertEqual(self.commands, ["ls", "ls", "inspect"])


@unittest.skipUnless(sys.platform == "linux", "send.sh uses Linux runner tools")
class SendTests(unittest.TestCase):
    sha = "a" * 40
    repo = "ProofMesh-org/proofmesh-daemon"

    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.runner = self.home / "runner"
        self.artifact = self.home / "candidate files"
        tools = self.home / "bin"
        for directory in (self.runner, self.artifact, tools):
            directory.mkdir()
        # No inherited PATH, credentials, ssh config or Bash startup files.
        for cmd in "bash cat cmp head mktemp rm sha256sum stat tar timeout".split():
            (tools / cmd).symlink_to("/usr/bin/" + cmd)
        (tools / "python3").symlink_to(sys.executable)
        for cmd, body in {
            "gh": """echo gh >> "$HOME/calls"
                printf '%s\\n' "$@" > "$HOME/query"
                printf '%s\\n' "$FAKE_HEAD" """,
            "ssh": """echo ssh >> "$HOME/calls"
                printf '%s\\0' "$@" > "$HOME/args"
                cat > "$HOME/data"
                command=${!#}
                case "${FAKE_RECEIPT:-valid}" in
                    valid) echo "Docker staging verified ${command##* }" ;;
                    empty) : ;;
                    stale) echo "Docker staging verified other" ;;
                    extra) echo "Docker staging verified ${command##* }"; echo extra ;;
                esac
                exit "${FAKE_SSH_RC:-0}" """,
        }.items():
            (tools / cmd).write_text("#!/bin/bash\nset -eu\n" + body + "\n")
            (tools / cmd).chmod(0o700)
        self.calls = self.home / "calls"
        self.calls.touch()
        self.env = {
            "PATH": str(tools), "HOME": str(self.home), "RUNNER_TEMP": str(self.runner),
            "GITHUB_EVENT_NAME": "push", "GITHUB_REF": "refs/heads/dev", "GITHUB_REPOSITORY": self.repo,
            "GITHUB_SHA": self.sha, "GITHUB_RUN_ID": "42", "GITHUB_RUN_NUMBER": "3",
            "GITHUB_RUN_ATTEMPT": "1", "FAKE_HEAD": self.sha, "GH_TOKEN": "fake-token",
            "PMEV_DOCKER_STAGING_HOST": "staging.invalid", "PMEV_DOCKER_STAGING_PORT": "2222",
            "PMEV_DOCKER_STAGING_USER": "release", "PMEV_DOCKER_STAGING_SSH_KEY": "fake-key",
            "PMEV_DOCKER_STAGING_SSH_KNOWN_HOSTS": "fake-host-key",
        }
        self.make_artifact()

    def make_artifact(self):
        revision = read_pin()
        suffix = revision + "-r42-1"
        images = [{"tag": "proofmesh-daemon:pmev-server-" + suffix, "id": "sha256:" + "a" * 64},
                  {"tag": "proofmesh-local/pmev-worker:" + suffix, "id": "sha256:" + "b" * 64}]
        path = self.artifact / "pmev-images.tar.gz"
        path.write_bytes(b"synthetic archive payload")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        data = json.dumps({
            "schema_version": 1, "source": "dev-push", "daemon_commit": self.sha, "tested_checkout": self.sha,
            "upstream_commit": revision, "platform": "linux/amd64", "images": images,
            "run_id": "42", "run_number": "3", "run_attempt": "1",
            "runtime_digest": "1" * 64, "compatibility_digest": "2" * 64,
            "archive_sha256": digest,
        }).encode()
        (self.artifact / "manifest.json").write_bytes(data)
        (self.artifact / "SHA256SUMS").write_text(
            f"{digest}  pmev-images.tar.gz\n{hashlib.sha256(data).hexdigest()}  manifest.json\n")

    def send(self, **env):
        result = subprocess.run(
            ["/bin/bash", "--noprofile", "--norc", "pmev/staging/send.sh", self.artifact],
            cwd=Path(__file__).resolve().parents[1], env=self.env | env,
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
        self.assertEqual(list(self.runner.iterdir()), [])
        for value in ("fake-token", "fake-key", "fake-host-key"):
            self.assertNotIn(value, result.stdout + result.stderr)
        return result

    def test_stale_head_stops_before_ssh(self):
        self.assertNotEqual(self.send(FAKE_HEAD="b" * 40).returncode, 0)
        self.assertEqual(self.calls.read_text().splitlines(), ["gh"])

    def test_wrong_identity_stops_before_ssh(self):
        for field, value in {"GITHUB_RUN_ID": "43", "GITHUB_RUN_NUMBER": "4",
                             "GITHUB_RUN_ATTEMPT": "2", "GITHUB_REPOSITORY": "other/daemon",
                             "GITHUB_EVENT_NAME": "pull_request", "GITHUB_REF": "refs/heads/main",
                             "GITHUB_SHA": "c" * 40}.items():
            with self.subTest(field=field):
                head = value if field == "GITHUB_SHA" else self.sha
                self.assertNotEqual(self.send(FAKE_HEAD=head, **{field: value}).returncode, 0)
                self.assertNotIn("ssh", self.calls.read_text().splitlines())

    def test_remote_failure_is_not_retried(self):
        for status, message in ((20, "reverted"), (255, "unknown")):
            with self.subTest(status=status):
                self.calls.write_text("")
                result = self.send(FAKE_SSH_RC=str(status))
                self.assertEqual(result.returncode, status)
                self.assertIn(message, result.stderr)
                self.assertEqual(self.calls.read_text().splitlines(), ["gh", "ssh"])

    def test_zero_exit_without_matching_receipt_is_unknown(self):
        for mode in ("empty", "stale", "extra"):
            with self.subTest(mode=mode):
                result = self.send(FAKE_RECEIPT=mode)
                self.assertEqual(result.returncode, 30)
                self.assertIn("unknown", result.stderr)

    def test_matching_head_sends_one_bounded_ustar(self):
        result = self.send()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls.read_text().splitlines(), ["gh", "ssh"])
        self.assertIn(f"repos/{self.repo}/git/ref/heads/dev", (self.home / "query").read_text())
        args = (self.home / "args").read_bytes().decode().split("\0")[:-1]
        self.assertIn("StrictHostKeyChecking=yes", args)
        payload = (self.home / "data").read_bytes()
        self.assertLessEqual(len(payload), 512 << 20)
        header = f"pmev-docker-v1 {self.sha} 42 3 1 {len(payload)} {hashlib.sha256(payload).hexdigest()}"
        self.assertEqual(args[-2:], ["release@staging.invalid", header])
        with tarfile.open(fileobj=io.BytesIO(payload), mode="r:") as archive:
            self.assertCountEqual(archive.getnames(), [p.name for p in self.artifact.iterdir()])
            for item in archive:
                self.assertEqual(item.type, tarfile.REGTYPE)
                self.assertEqual(payload[item.offset + 257:item.offset + 263], b"ustar\0")
                self.assertEqual(archive.extractfile(item).read(), (self.artifact / item.name).read_bytes())
