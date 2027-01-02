"""Offline checks for the release rehearsal. No Docker engine or credentials."""
import json
import os
import re
import tempfile
import unittest
from contextlib import nullcontext
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock, patch

import pmev_rehearse as drill
from pmev.staging import package, transaction

ROOT = Path(__file__).resolve().parents[1]


def manifest(run_number="1", *, pull_request=True):
    upstream = "c" * 40
    suffix = f"{upstream}-r99-2"
    return {
        "schema_version": 1, "source": "ci-only", "platform": "linux/amd64",
        "daemon_commit": "a" * 40, "tested_checkout": ("b" if pull_request else "a") * 40,
        "upstream_commit": upstream, "run_id": "99", "run_number": str(run_number), "run_attempt": "2",
        "runtime_digest": "d" * 64, "compatibility_digest": "e" * 64, "archive_sha256": "f" * 64,
        "images": [
            {"tag": f"proofmesh-daemon:pmev-server-{suffix}", "id": "sha256:" + "1" * 64},
            {"tag": f"proofmesh-local/pmev-worker:{suffix}", "id": "sha256:" + "2" * 64},
        ],
    }


class RehearsalInputsTests(unittest.TestCase):
    def setUp(self):
        for name in ("subprocess.Popen", "os.system"):
            guard = self.enterContext(patch(name, side_effect=AssertionError("unexpected command")))
            self.addCleanup(guard.assert_not_called)
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.sample = root / "sample"
        self.artifact = root / "pmev-image-artifact"
        self.argv = [str(self.sample), str(self.artifact)]
        self.artifact.mkdir()
        (self.sample / "run/config").mkdir(parents=True)
        (self.sample / "tls").mkdir()
        for name in ("compose.yml", "offline.yml", "compose.pmev.yml", "compose.pmev.small.yml",
                     "compose.pmev.private.yml", "run/server.env", "run/shadow.env",
                     "run/old-l1-ca.pem", "tls/l1.crt", "tls/l1.key"):
            (self.sample / name).write_bytes(b"fixture\n")
        self.enterContext(patch.dict(os.environ, {
            "GITHUB_ACTIONS": "true", "GITHUB_JOB": "pmev", "RUNNER_ENVIRONMENT": "github-hosted",
            "RUNNER_OS": "Linux", "RUNNER_ARCH": "X64", "RUNNER_TEMP": str(root),
        }, clear=True))

    def test_hosted_runner_uses_fresh_project(self):
        sample, artifact, project = drill.inputs(self.argv)
        self.assertEqual((sample, artifact), (self.sample, self.artifact))
        self.assertRegex(project, r"^pmev-drill-[0-9a-f]+$")
        self.assertNotEqual(project, drill.inputs(self.argv)[2])

    def test_rejects_other_runners_engines_and_existing_projects(self):
        for key, value in {
            "GITHUB_ACTIONS": "false", "GITHUB_JOB": "deploy", "RUNNER_ENVIRONMENT": "self-hosted",
            "RUNNER_OS": "Windows", "RUNNER_ARCH": "ARM64", "RUNNER_TEMP": "",
            "DOCKER_HOST": "tcp://example.invalid:2375", "DOCKER_CONTEXT": "other",
            "COMPOSE_PROJECT_NAME": "existing",
        }.items():
            with self.subTest(key=key), patch.dict(os.environ, {key: value}):
                with self.assertRaises(RuntimeError):
                    drill.inputs(self.argv)

    def test_rejects_wrong_paths_and_incomplete_fixture(self):
        sample, artifact = self.argv
        for args in ([sample], [sample, artifact, "extra"], [artifact, sample],
                     [str(self.sample / ".." / "sample"), artifact], [sample, sample]):
            with self.subTest(args=args), self.assertRaises(RuntimeError):
                drill.inputs(args)
        (self.sample / "offline.yml").unlink()
        with self.assertRaises(RuntimeError):
            drill.inputs(self.argv)

    def test_fixture_uses_only_the_current_run_and_synthetic_config(self):
        source = manifest()
        root = self.sample.parent / "daemon"
        (root / "pmev").mkdir(parents=True)
        smoke = (ROOT / "pmev/smoke.sh").read_text(encoding="utf-8")
        (root / "pmev/smoke.sh").write_text(smoke, encoding="utf-8")
        for name, tag in (("offline.yml", "YAML"), ("run/server.env", "ENV"), ("run/shadow.env", "ENV")):
            start = f"/{Path(name).name}\" <<'{tag}'\n"
            body = smoke.split(start)[1].split("\n" + tag + "\n")[0]
            (self.sample / name).write_text(body + "\n", encoding="utf-8")
        for path in self.sample.glob("compose*.yml"):
            data = (ROOT / path.name).read_text(encoding="utf-8")
            (root / path.name).write_text(data, encoding="utf-8")
            if path.name == "compose.yml":
                data = re.sub(r"(?m)^# include:.*", "include: [{path: [compose.pmev.yml, "
                              "compose.pmev.small.yml, compose.pmev.private.yml]}]", data)
            elif path.name == "compose.pmev.private.yml":
                data += "    internal: true\n"
            path.write_text(data, encoding="utf-8")
        os.environ.update({
            "GITHUB_WORKSPACE": str(root.parent), "PMEV_SOURCE": str(root.parent / "upstream"),
            "GITHUB_SHA": source["tested_checkout"], "GITHUB_RUN_ID": "99",
            "GITHUB_RUN_ATTEMPT": "2", "GITHUB_RUN_NUMBER": "1",
            "PMEV_SERVER_IMAGE": source["images"][0]["tag"], "PMEV_WORKER_IMAGE": source["images"][1]["tag"],
            "PMEV_SERVER_ID": source["images"][0]["id"], "PMEV_WORKER_ID": source["images"][1]["id"],
            "PMEV_REVISION": source["upstream_commit"], "GH_TOKEN": "must-not-leak",
        })
        args = self.sample, "pmev-drill-x", self.sample.parent, source
        with patch.object(Path, "cwd", return_value=root):
            command, env = drill.fixture(*args)
            self.assertEqual(command[2:6], ["--env-file", "/dev/null", "-p", args[1]])
            self.assertNotIn("GH_TOKEN", env)
            self.assertEqual(env["PMEV_DIR"], str(self.sample / "run"))
            with patch.dict(os.environ, GITHUB_RUN_ATTEMPT="3"), self.assertRaises(RuntimeError):
                drill.fixture(*args)
            (self.sample / "offline.yml").write_text("services: {}\n")
            with self.assertRaises(RuntimeError):
                drill.fixture(*args)


class RehearsalTests(unittest.TestCase):
    def setUp(self):
        # Exercise the real state machine everywhere. Only POSIX has directory flock/fsync.
        if os.name != "posix":
            records = {}
            self.enterContext(patch.object(transaction, "_locked",
                                           lambda path: nullcontext(lambda data: records.update({path: data}))))
            self.enterContext(patch.object(transaction, "_read", records.get))

    def releases(self):
        old, failed, retry = drill.rehearsal_manifests(manifest())
        for image, digit in zip(old["images"], ("3", "4"), strict=True):
            image["id"] = "sha256:" + digit * 64
        return old, failed, retry

    def test_first_pr_run_and_later_push_keep_artifact_identity(self):
        for source, numbers in ((manifest(), ("1", "2", "3")),
                                (manifest("42", pull_request=False), ("41", "42", "43"))):
            original = deepcopy(source)
            releases = drill.rehearsal_manifests(source)
            self.assertEqual(releases[1], dict(original, run_number=numbers[1]))
            for n, release in zip(numbers, releases, strict=True):
                package.validate_manifest(release)
                self.assertEqual(release["run_number"], n)
                for key in ("daemon_commit", "tested_checkout", "upstream_commit",
                            "runtime_digest", "compatibility_digest"):
                    self.assertEqual(release[key], original[key])
                release["images"][0]["id"] = "changed"
            self.assertEqual(source, original)

    def test_workflow_rehearses_reloaded_images_before_upload(self):
        workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        job = re.search(r"(?ms)^  pmev: *\n(.*?)(?=^  [\w-]+:|\Z)", workflow)[1]
        archive = job.index("docker load ")
        rehearsal = job.index("tests/pmev_rehearse.py")
        upload = job.index("uses: actions/upload-artifact@")
        self.assertLess(archive, rehearsal)
        self.assertLess(rehearsal, upload)
        self.assertNotRegex(job[archive:upload], r"(?m)^ *(?:if:|continue-on-error:|exit\b|set +\+e)|\|\|")

    def test_ambiguous_project_ownership_prevents_cleanup(self):
        project = "pmev-drill-" + "0" * 16
        fake = Mock(side_effect=["other", "", "", "", project + "_pmev-server-state", ""])
        with self.assertRaisesRegex(RuntimeError, "ownership"):
            drill.inventory(project, fake)
        self.assertTrue(all(c.args[1] == "ls" for c in fake.call_args_list))

    def test_cleanup_uses_only_the_isolated_project_after_failure(self):
        project = "pmev-drill-" + "0" * 16
        volume = project + "_pmev-server-state"
        compose = ["docker", "compose", "--env-file", "/dev/null", "-p", project, "-f", "a", "-f", "b"]
        fake = Mock()
        with patch.object(drill, "preflight"), patch.object(
                drill, "inventory", side_effect=[{"volume": {volume}}, {"volume": set()}]):
            with self.assertRaisesRegex(RuntimeError, "project"):
                with drill.isolated_project(compose, "existing", fake):
                    self.fail()
            fake.assert_not_called()
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                with drill.isolated_project(compose, project, fake):
                    raise RuntimeError("interrupted")
            self.assertEqual([c.args for c in fake.call_args_list], [
                (*compose[1:], "down", "--timeout", "20"), ("volume", "rm", volume)])

    def test_metadata_baseline_is_distinct_and_temporary(self):
        old, candidate, _ = drill.rehearsal_manifests(manifest())
        image, source = old["images"][0], candidate["images"][0]
        derived = "sha256:" + "9" * 64
        key, token, cid = "org.proofmesh.pmev.rehearsal", "b" * 32, "e" * 64
        metadata = json.dumps([{"Config": {"Labels": {key: token}}}])
        fake = Mock(side_effect=["", cid, derived, cid, "", derived, derived, metadata, "", ""])
        with patch.object(drill.secrets, "token_hex", return_value=token), self.assertRaisesRegex(RuntimeError, "abort"):
            with drill.local_image(fake, source, image, True):
                self.assertEqual(image["id"], derived)
                self.assertNotEqual(image["id"], source["id"])
                raise RuntimeError("abort")
        calls = [c.args for c in fake.call_args_list]
        self.assertEqual(calls[1], ("create", "--pull=never", "--network=none", "--label", key + "=" + token,
                                    source["tag"]))
        self.assertIn(("container", "rm", "-v", cid), calls)
        self.assertIn(("image", "rm", image["tag"]), calls)
        fake = Mock(return_value=derived)
        with self.assertRaisesRegex(RuntimeError, "exists"):
            with drill.local_image(fake, source, image, True):
                self.fail()
        fake.assert_called_once_with("image", "ls", "--quiet", image["tag"])

    def test_an_unexpected_failure_is_never_mistaken_for_a_verified_rollback(self):
        old, failed, new = self.releases()
        for case in ("good", "preflight", "not ready", "wrong network", "recovery failed",
                     "false positive", "unrelated failure"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as folder:
                state = Path(folder)
                stack, stage = Mock(), Mock()
                failure = RuntimeError("PMEV container unhealthy")
                if case == "false positive":
                    failure = None
                elif case == "unrelated failure":
                    failure = RuntimeError("another failure")
                stack.verify.side_effect = [None, None, None, failure, None, None, None]
                if case == "preflight":
                    stack.preflight.side_effect = RuntimeError()
                elif case == "not ready":
                    stack.verify.side_effect = [None, None, RuntimeError(), None]
                elif case == "wrong network":
                    stage.side_effect = [None, RuntimeError()]
                elif case == "recovery failed":
                    stack.prepare_recovery.side_effect = RuntimeError()

                args = transaction, state, stack, (old, failed, new), stage
                if case == "good":
                    drill.exercise(*args)
                    self.assertEqual(transaction.current(state), new)
                    self.assertEqual([c.args for c in stage.call_args_list], [
                        ("baseline", old), ("candidate", failed), ("rollback", old), ("success", new)])
                    self.assertEqual([c.args[0] for c in stack.apply.call_args_list], [failed, old, new])
                else:
                    with self.assertRaises(RuntimeError):
                        drill.exercise(*args)
                    self.assertEqual(transaction.current(state), old)

    def test_partial_switch_uses_only_the_two_pmev_services(self):
        from pmev.staging import runtime

        old, new, _ = self.releases()
        before, after = (m["images"][0]["tag"] for m in (old, new))
        compose = ["docker", "compose", "--env-file", "/dev/null", "-p", "drill"]
        stack = runtime.Stack(compose, {"PATH": ""})
        server, shadow = "pmev-server", "pmev-shadow"
        events = []

        def docker(argv, env, **kwargs):
            self.assertEqual(argv[:len(compose)], compose)
            command, service = argv[len(compose)], argv[-1]
            self.assertIn(command, ("up", "stop", "rm"))
            self.assertIn(service, (server, shadow))
            if command == "up":
                self.assertIn("--no-deps", argv)
                self.assertIn("--no-build", argv)
                self.assertIn("never", argv)
                tag = env["PMEV_SERVER_IMAGE"]
                events.append((tag, service))
                if tag == after and service == shadow:
                    raise RuntimeError("injected shadow startup failure")
            return ""

        with (
            tempfile.TemporaryDirectory() as folder,
            patch("subprocess.Popen", side_effect=AssertionError("unexpected process")) as process,
            patch.object(stack, "preflight"),
            patch.object(stack, "prepare_recovery") as recovery,
            patch.object(runtime, "_run", docker),
            patch.object(runtime.health, "check") as check,
        ):
            state = Path(folder)
            self.assertEqual(transaction.adopt(state, old, stack), 0)
            self.assertEqual(transaction.deploy(state, new, stack), 20)
            recovery.assert_called_once_with(old, new)
            self.assertEqual(transaction.current(state), old)
            with patch.object(stack, "apply") as apply:
                self.assertEqual(transaction.deploy(state, new, stack), 10)
                apply.assert_not_called()
            self.assertEqual(check.call_args.args[2], old)
            self.assertEqual(events, [(after, server), (after, shadow), (before, server), (before, shadow)])
            process.assert_not_called()


class RehearsalStageTests(unittest.TestCase):
    def test_stage_requires_original_bridge_volumes_and_current_shadow_owner(self):
        from pmev_rehearse import inspect_stage

        project = "pmev-drill-" + "a" * 16
        bridge = project + "_pmev-l1"
        owner = "com.docker.compose.project"
        server = {"tag": "local:server", "id": "sha256:" + "a" * 64}
        worker = {"tag": "local:worker", "id": "sha256:" + "b" * 64}
        manifest = {"images": [server, worker]}
        ids = ["1" * 64, "2" * 64, "3" * 64, "4" * 64]
        names = ("pmev-server", "pmev-shadow", "primary", "listener")
        rows = []
        for name, cid in zip(names, ids, strict=True):
            labels = {owner: project, "com.docker.compose.service": name}
            rows.append({"Id": cid, "Config": {"Labels": labels},
                         "State": {"Status": "running"}, "RestartCount": 0})
        center, shadow = rows[:2]
        for row, name in zip(rows[:2], names[:2], strict=True):
            row["Image"] = server["id"]
            row["Config"].update(Image=server["tag"], Cmd=[name.removeprefix("pmev-")])
            row["Mounts"] = [{"Type": "volume", "Name": f"{project}_{name}-state",
                              "Destination": f"/var/lib/{name}", "RW": True}]
        network = {"Id": "5" * 64, "Internal": True, "Labels": {owner: project},
                   "Containers": {ids[0]: {}}}
        link = {"NetworkID": network["Id"], "IPAddress": "172.30.87.2"}
        center["NetworkSettings"] = {"Networks": {bridge: link}}
        shadow["HostConfig"] = {"NetworkMode": "container:" + ids[0]}
        namespaces = {cid: "net:[123]" for cid in ids[:2]}

        def docker(*args):
            responses = {
                ("ps", "-aq", "--no-trunc", "--filter", f"label={owner}={project}"): "\n".join(ids),
                ("container", "inspect", *ids): json.dumps(rows),
                ("network", "inspect", bridge): json.dumps([network]),
            }
            for item in manifest["images"]:
                responses["image", "inspect", "--format", "{{.Id}}", item["tag"]] = item["id"]
            for cid, ns in namespaces.items():
                responses["exec", cid, "readlink", "/proc/self/ns/net"] = ns
            self.assertIn(args, responses)
            return responses[args]

        current = inspect_stage(project, manifest, docker)
        old_server = "6" * 64
        previous = current._replace(
            containers={"pmev-server": old_server, "pmev-shadow": "7" * 64},
            images=("sha256:" + "c" * 64, "sha256:" + "d" * 64),
        )
        self.assertEqual(inspect_stage(project, manifest, docker, previous), current)
        cases = (
            ("foreign container", center["Config"]["Labels"], {owner: "other"}),
            ("foreign bridge", network["Labels"], {owner: "other"}),
            ("wrong bridge ID", link, {"NetworkID": "8" * 64}),
            ("external bridge", network, {"Internal": False}),
            ("foreign volume", center["Mounts"][0], {"Name": "other_pmev-server-state"}),
            ("shared volume", shadow["Mounts"][0], {"Name": center["Mounts"][0]["Name"]}),
            ("wrong mount type", shadow["Mounts"][0], {"Type": "bind"}),
            ("read-only state", center["Mounts"][0], {"RW": False}),
            ("wrong mount path", shadow["Mounts"][0], {"Destination": "/var/lib/other"}),
            ("old owner", shadow["HostConfig"], {"NetworkMode": "container:" + old_server}),
            ("stale live namespace", namespaces, {ids[1]: "net:[456]"}),
        )
        for reason, target, change in cases:
            with self.subTest(reason=reason), patch.dict(target, change), self.assertRaises(RuntimeError):
                inspect_stage(project, manifest, docker, previous)
        with self.assertRaises(RuntimeError):
            inspect_stage(project, manifest, docker, previous._replace(network="9" * 64))
