"""Offline release checks. No Docker client, listener or site configuration is used."""
import json
import subprocess
import tempfile
import traceback
import unittest
from pathlib import Path
from unittest.mock import patch

from pmev.staging import health


def inspected(role: str, root: Path) -> dict:
    """Fresh docker inspect fixture for Compose small + private, root = PMEV_DIR."""
    if role not in ("server", "shadow"):
        raise ValueError(role)
    server = role == "server"
    project, service = "pmev-test", f"pmev-{role}"
    network = f"{project}_pmev-l1"
    memory = (2048 if server else 256) << 20
    binds = [f"{role}.env", "config" if server else "old-l1-ca.pem"]
    mounts = [{"Type": "bind", "Source": (root / name).as_posix(),
               "Destination": f"/etc/pmev/{name}", "RW": False} for name in binds]
    mounts.append({"Type": "volume", "Name": f"{project}_{service}-state",
                   "Destination": f"/var/lib/{service}", "RW": True})
    env = ["HOME=/home/pmev", "MALLOC_ARENA_MAX=2", "TMPDIR=/tmp"]
    security = ["no-new-privileges:true", "apparmor=pmev-worker"]
    if server:
        env += ["PM_VERIFY_STATE=/var/lib/pmev-server", "PM_VERIFY_BIND=127.0.0.1:19791",
                "PM_VERIFY_CAPABILITY=lean4:l1", "PM_VERIFY_HOLD_QUARANTINE_NOTICES=1",
                "PM_VERIFY_EDGE_BIND=127.0.0.1:19792",
                "PM_VERIFY_EDGE_ENVIRONMENTS=/etc/pmev/config/environments.json",
                "PM_VERIFY_EDGE_PACK_TRUST_ROOT=/etc/pmev/config/pack-trust.json",
                "PM_VERIFY_CENTRAL_REVIEW=/etc/pmev/config/central.json"]
        security += ["writable-cgroups=true", "systempaths=unconfined",
                     'seccomp={"defaultAction":"SCMP_ACT_ERRNO"}']
    else:
        env += ["PM_SHADOW_STATE=/var/lib/pmev-shadow", "PM_SHADOW_LANES=L1",
                "PM_SHADOW_L1_BIND=0.0.0.0:18781", "PM_SHADOW_ALLOW_NON_LOOPBACK=1",
                "PM_SHADOW_L1_CANDIDATE_URL=http://127.0.0.1:19791",
                "SSL_CERT_FILE=/etc/pmev/old-l1-ca.pem"]
    return {
        "Id": ("b" if server else "c") * 64, "Image": "sha256:" + "a" * 64,
        "RestartCount": 0, "AppArmorProfile": "pmev-worker", "Mounts": mounts,
        "State": {"Running": True, "Status": "running", "Health": {"Status": "healthy"},
                  "StartedAt": "2027-01-01T00:00:00.123456789Z", "Pid": 101 if server else 102,
                  "Paused": False, "Restarting": False, "Dead": False, "OOMKilled": False},
        "Config": {
            "Env": env,
            "Entrypoint": ["/usr/local/bin/pmev-entrypoint"], "Cmd": [role],
            "StopTimeout": 960 if server else 60,
            "Labels": {"com.docker.compose.project": project, "com.docker.compose.service": service,
                       "com.docker.compose.oneoff": "False"},
        },
        "HostConfig": {
            "Memory": memory, "MemorySwap": memory, "NanoCpus": (2 if server else 1) * 10**9,
            "PidsLimit": 512 if server else 64, "RestartPolicy": {"Name": "unless-stopped"},
            "ReadonlyRootfs": True, "Privileged": False, "CgroupnsMode": "private",
            "CapDrop": ["ALL"], "CapAdd": (["CHOWN"] if server else []) + ["SETUID", "SETGID"],
            "SecurityOpt": security, "PortBindings": {}, "PublishAllPorts": False,
            "NetworkMode": network if server else "container:" + "b" * 64,
            "Tmpfs": {"/tmp": "rw,noexec,nosuid,nodev,size=" + ("1g" if server else "64m")},
            "Ulimits": [{"Name": "nofile", "Soft": 65536, "Hard": 65536}],
        },
        "NetworkSettings": {
            "Ports": {"19791/tcp": None, "19792/tcp": None, "18781/tcp": None} if server else {},
            "Networks": {network: {"IPAddress": "172.30.87.2", "IPPrefixLen": 29,
                                   "Gateway": "172.30.87.1"}} if server else {},
        },
    }


class HealthTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="PRIVATE_FIXTURE_")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "config").mkdir()
        self.central = self.root / "config/central.json"
        self.offered = self.root / "config/environments.json"
        self.program = "/etc/pmev/config/kproof-replay/kproof-replay"
        self.limits = dict(workers=1, replay_workers=1, compiler_parallel=1,
                           kernel_threads=1, kernel_memory_mb=768, compiler_memory_mb=768)
        self.cfg = dict(preload=["Init"], resources=self.limits, replay={"program": self.program})
        self.valid = json.dumps({"env-v1": self.cfg}).encode()
        self.central.write_bytes(self.valid)
        self.offered.write_bytes(b'{"env-v1":{}}')

        (self.root / "server.env").write_bytes(b"PM_VERIFY_ENVIRONMENT=env-v1\nPM_VERIFY_SUBMIT_TOKEN=PRIVATE_FIXTURE\n")
        (self.root / "shadow.env").write_bytes(b"PM_SHADOW_L1_PRIMARY_URL=https://172.30.87.1:18791\n")
        self.server, self.shadow = [inspected(role, self.root) for role in ("server", "shadow")]
        self.compose = ["docker", "compose", "-p", "pmev-test"]
        self.manifest = {"images": [{"id": self.server["Image"]}]}
        self.started = self.server["State"]["StartedAt"]
        stamp = "2027-01-02T01:02:03.123456Z"
        self.prefix = f"{stamp} {stamp}  INFO pmev_server::"
        self.logs = {
            self.server["Id"]: self.prefix + "central_setup: central review is ready environment=env-v1",
            self.shadow["Id"]: self.prefix + "shadow: relaying to the previous verifier lane=L1 address=0.0.0.0:18781",
        }
        self.process = f"103 101 Sl {self.program} Init"
        self.response = '{"ok":true}\n200'
        self.challenge = "\n401"
        self.events = "oom 0\noom_kill 0"
        self.calls = []
        self.enterContext(patch.object(health, "_run", self.command))
        self.http = self.enterContext(patch.object(health.http.client, "HTTPConnection"))
        self.primary = self.http.return_value.getresponse.return_value.__enter__.return_value
        self.primary.status = 200
        self.primary.length = 0
        self.primary.read.return_value = b'{"ok":true}'
        self.now = 0
        self.enterContext(patch.object(health, "time", self))

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds

    def check(self, **kw):
        health.check(self.compose, {"PMEV_DIR": str(self.root)}, self.manifest, timeout=16, **kw)

    def command(self, args, env, deadline, *, logs=False):
        self.calls.append(args)
        self.assertNotIn("PRIVATE_FIXTURE", str(args))
        if args[:2] == ["docker", "compose"]:
            self.assertEqual(args[:-1], self.compose + ["ps", "--all", "-q"])
            return (self.server if args[-1] == "pmev-server" else self.shadow)["Id"]
        op = args[1]
        cid = args[2] if op in ("exec", "top") else args[-1]
        container = {c["Id"]: c for c in (self.server, self.shadow)}[cid]
        if op == "inspect":
            return json.dumps([container])
        if op == "logs":
            self.assertTrue(logs)
            self.assertEqual(args[2:5], ["--timestamps", "--since", self.started])
            return self.logs[cid]
        if op == "top":
            return "PID PPID STAT COMMAND\n101 1 S pmev-server\n" + self.process
        if op == "exec" and args[3] == "cat":
            mb, pids, cpu = (2048, 512, 2) if container is self.server else (256, 64, 1)
            return f"{mb << 20}\n0\n{pids}\n{cpu * 100000} 100000\n{self.events}\n"
        self.assertEqual(args[1:4], ["exec", cid, "curl"])
        self.assertIn("--noproxy", args)
        self.assertNotIn("-k", args)
        if args[-1].startswith("https://"):
            self.assertIn("/etc/pmev/old-l1-ca.pem", args)
        if args[-1] == "https://172.30.87.1:18791/v1/status":
            self.assertIn("POST", args)
            self.assertNotIn("Authorization", str(args))
            return self.challenge
        self.assertNotIn("POST", args)
        self.assertIn(args[-1], ["http://127.0.0.1:19791/healthz", "http://127.0.0.1:18781/healthz",
                                 "https://172.30.87.1:18791/healthz"])
        return self.response

    def reject(self):
        with self.assertRaises(RuntimeError) as caught:
            self.check()
        self.assertNotIn("PRIVATE_FIXTURE", "".join(traceback.format_exception(caught.exception)))

    def test_small_init(self):
        self.assertEqual(health.settings(self.root), ("env-v1", self.program))

    def test_profile(self):
        cases = [dict(preload=["Init", "Mathlib"]), dict(sieve={}), dict(resources={}),
                 dict(resources=dict(self.limits, workers=True)),
                 dict(resources=dict(self.limits, kernel_memory_mb=768.0)),
                 dict(replay={"program": "/etc/pmev/config/../PRIVATE_FIXTURE"}),
                 dict(replay={"program": "/tmp/PRIVATE_FIXTURE"}), dict(replay={})]
        cases.extend(dict(resources={**self.limits, k: v + 1}) for k, v in self.limits.items())
        for change in cases:
            with self.subTest(change=change):
                self.central.write_bytes(json.dumps({"env-v1": self.cfg | change}).encode())
                self.reject()

    def test_files_and_environment(self):
        for raw in (b'{"env-v10":{}}', b'{"env-v1":null}', b'{"env-v1":{},"other":{}}',
                    b'{"env-v1":{},"env-v1":{}}', b'[]', b'PRIVATE_FIXTURE', b'\xff'):
            with self.subTest(raw=raw):
                self.offered.write_bytes(raw)
                self.reject()
        self.offered.write_bytes(b'{"env-v1":{}}')
        self.central.write_bytes(self.valid.replace(b'"workers":', b'"workers": 2, "workers":'))
        self.reject()
        self.central.unlink()
        self.reject()

    def test_full_stack_and_center_only(self):
        self.primary.status = 503
        self.check(server_only=True)
        self.http.assert_not_called()
        self.primary.status = 200
        self.assertFalse(any("pmev-shadow" in a for a in self.calls))
        self.assertEqual(self.now, 10)
        self.check()
        self.assertEqual(self.now, 20)
        self.http.assert_called_with("127.0.0.1", 8791, timeout=3)
        self.assertEqual(sum(a[-1].endswith("/v1/status") for a in self.calls), 3)

    def test_config_routing(self):
        for raw in (b"", b"PM_VERIFY_ENVIRONMENT=env-v10\n",
                    b"PM_VERIFY_ENVIRONMENT=env-v1\nPM_VERIFY_ENVIRONMENT=env-v1\n"):
            (self.root / "server.env").write_bytes(raw)
            self.reject()
        (self.root / "server.env").write_bytes(b"PM_VERIFY_ENVIRONMENT=env-v1\n")
        (self.root / "shadow.env").write_bytes(b"PM_SHADOW_L1_PRIMARY_URL=https://PRIVATE_FIXTURE\n")
        self.reject()
        self.http.assert_not_called()
        self.assertFalse(self.calls)

    def test_runtime_drift(self):
        for obj, key, bad in [
            (self.server, "Image", "sha256:" + "d" * 64),
            (self.shadow, "Image", "sha256:" + "e" * 64),
            (self.server["State"], "OOMKilled", True),
            (self.shadow["State"]["Health"], "Status", "unhealthy"),
            (self.server["HostConfig"], "NanoCpus", 10**9),
            (self.server["HostConfig"], "CgroupnsMode", "host"),
            (self.shadow["HostConfig"], "SecurityOpt", []),
            (self.shadow["HostConfig"], "CapAdd", ["SYS_ADMIN"]),
            (self.server["HostConfig"], "MemorySwap", -1),
            (self.shadow["HostConfig"], "PidsLimit", 0),
            (self.shadow["HostConfig"], "Memory", 1 << 30),
            (self.server["HostConfig"], "NetworkMode", "host"),
            (self.shadow["HostConfig"], "NetworkMode", "container:" + "f" * 64),
            (self.server["HostConfig"], "PortBindings", {"19791/tcp": [{}]}),
            (self.server["Mounts"][0], "RW", True),
            (self.shadow["Mounts"][1], "Source", "PRIVATE_FIXTURE"),
            (self.shadow["Mounts"][2], "Name", "wrong-state"),
            (self.shadow["Config"], "Env", ["PM_SHADOW_LANES=L2"]),
        ]:
            with self.subTest(key=key), patch.dict(obj, {key: bad}):
                self.reject()

    def test_fresh_environment_and_relay(self):
        for cid, log in list(self.logs.items()):
            for invalid in ("", log.replace("2027", "2026", 1),
                            "detail=" + log, log + "0", log.replace("INFO", "ERROR")):
                with self.subTest(invalid=invalid), patch.dict(self.logs, {cid: invalid}):
                    self.reject()
        for row in ("central_setup: no central review; delivered proofs wait",
                    "shadow: cannot open the shadow journal; relaying without comparison",
                    "shadow: shadow journal failed error=PRIVATE_FIXTURE"):
            cid = self.shadow["Id"] if row.startswith("shadow") else self.server["Id"]
            error = self.prefix.replace("INFO", "ERROR") + row
            with patch.dict(self.logs, {cid: self.logs[cid] + "\n" + error}):
                self.reject()

    def test_shutdown_overrides_attached(self):
        self.logs[self.server["Id"]] += "\n" + self.prefix.removesuffix("::") + ": shutting down"
        self.reject()
        self.assertEqual(self.now, 0)

    def test_exited_unrelated_or_ambiguous_replay(self):
        good = self.process
        for self.process in ("", good.replace("101", "1"), good.replace("Sl", "Z"),
                             good.replace("Sl", "T"), good.replace("Init", "Mathlib"),
                             good + "\n" + good.replace("103", "104")):
            self.reject()

    def test_old_primary_challenge_and_bodies(self):
        self.primary.status = 503
        self.reject()
        self.assertFalse(self.calls)
        self.primary.status = 200
        self.primary.length = 1
        self.reject()
        self.primary.length = 0
        self.challenge = "\n200"
        self.reject()
        self.challenge = "\n401"
        for self.response in ('{"ok":true}\n302', '{"ok":true}\n503', '{"ok":1}\n200',
                              '{"ok":false,"ok":true}\n200', 'PRIVATE_FIXTURE\n200'):
            self.reject()

    def test_primary_must_finish_within_its_budget(self):
        def slow_read(size):
            self.now += 3.1
            return b'{"ok":true}'

        self.primary.read.side_effect = slow_read
        self.reject()
        self.assertFalse(self.calls)

    def test_cgroup_and_restart_during_final_probe(self):
        self.events = "oom 1\noom_kill 1"
        self.reject()
        self.events = "oom 0\noom_kill 0"
        def restart(*args):
            result = health_replay(*args)
            if self.now >= 10:
                self.server["RestartCount"] += 1
            return result

        health_replay = health._replay
        with patch.object(health, "_replay", restart):
            self.reject()


class CommandTests(unittest.TestCase):
    """Stub the Linux subprocess and pipe separately from the high-level fixture."""

    def setUp(self):
        self.popen = self.enterContext(patch.object(health.subprocess, "Popen"))
        self.proc = self.popen.return_value.__enter__.return_value
        self.proc.wait.return_value = 0
        selector = self.enterContext(patch.object(health.selectors, "DefaultSelector"))
        self.select = selector.return_value.__enter__.return_value.select
        self.select.return_value = [True]
        self.deadline = health.time.monotonic() + 5

    def test_stream_keeps_split_start_event_and_final_error(self):
        bulk = b"normal activity\n" * 4096
        self.proc.stdout.read.side_effect = [
            b"stamp INFO central review is rea", b"dy environment=env-v1\n", *([bulk] * 140),
            b"stamp ERROR shadow journal failed", b"",
        ]
        text = health._run(["docker", "logs"], {}, self.deadline, logs=True)
        self.assertEqual(text, "stamp INFO central review is ready environment=env-v1\n"
                               "stamp ERROR shadow journal failed\n")
        self.assertEqual(self.popen.call_args.kwargs["stderr"], subprocess.STDOUT)

    def test_short_command_failure_and_output_limit(self):
        self.proc.stdout.read.side_effect = [b"PRIVATE_FIXTURE", b""]
        self.proc.wait.return_value = 1
        with self.assertRaises(RuntimeError) as caught:
            health._run(["docker", "inspect"], {}, self.deadline)
        self.assertNotIn("PRIVATE_FIXTURE", str(caught.exception))
        self.proc.stdout.read.side_effect = [b"x" * 65536] * 17
        with self.assertRaisesRegex(RuntimeError, "output too large"):
            health._run(["docker", "inspect"], {}, self.deadline)
        self.select.return_value = []
        with self.assertRaisesRegex(RuntimeError, "timed out"):
            health._run(["docker", "inspect"], {}, self.deadline)


class HealthWaitTests(unittest.TestCase):
    def setUp(self):
        self.now = 100
        self.enterContext(patch.object(health, "time", self))
        self.sample = self.enterContext(patch.object(health, "sample"))

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.assertGreater(seconds, 0)
        self.now += seconds

    def test_rotation_and_unready_each_restart_stability_window(self):
        self.sample.side_effect = ["21", "21", "22", "22", None, "22", "22", "22"]
        health.check([], {}, {}, server_only=True, timeout=40)
        self.assertEqual(self.now, 135)
        seen = self.sample.call_args_list[0].args[-1]
        for call in self.sample.call_args_list:
            self.assertEqual(call.args[3:5], (True, 140))
            self.assertIs(call.args[-1], seen)

    def test_rotation_preserves_deadline_and_clips_last_sleep(self):
        self.sample.side_effect = ["21", "22", "22"]
        with self.assertRaises(RuntimeError):
            health.check([], {}, {}, timeout=12)
        self.assertEqual(self.sample.call_count, 3)
        self.assertEqual(self.now, 112)

    def test_last_probe_finishing_at_deadline_fails(self):
        def probe(*args):
            self.now += 1
            return "21"

        self.sample.side_effect = probe
        with self.assertRaises(RuntimeError):
            health.check([], {}, {}, timeout=13)
        self.assertEqual(self.sample.call_count, 3)

    def test_hard_error_is_immediate(self):
        self.sample.side_effect = RuntimeError("restarted")
        with self.assertRaises(RuntimeError):
            health.check([], {}, {})
        self.sample.assert_called_once()
        self.assertEqual(self.now, 100)
