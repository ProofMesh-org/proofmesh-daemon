"""Exercise the smoke assertions with synthetic credentials, never real Docker state."""
import json
from subprocess import CompletedProcess
import unittest
from unittest.mock import patch

import smoke_stack as smoke


class SmokeGuardTests(unittest.TestCase):
    def setUp(self):
        self.token = b"synthetic-private-credential"
        self.db_password = b"db-log-canary"
        self.notice = "已生成 Host 管理令牌\n".encode() + self.token + b"\n"
        self.logs = {}
        self.state = {"Name": "test_state", "Destination": "/state", "Type": "volume", "RW": True}
        self.mounts = {"host": [self.state], "web": [], "db": []}
        self.environment = {name: [] for name in self.mounts}

    def compose(self, label, command, *args):
        self.service = args[-1]
        if command == "logs":
            return CompletedProcess([], 0, *self.logs[self.service])
        self.assertEqual(command, "ps")
        return CompletedProcess([], 0, b"a"*64, b"")

    def inspect(self, args, **kwargs):
        self.assertEqual(args[:2], ["docker", "inspect"])
        return json.dumps([{
            "Config": {"Env": self.environment[self.service]},
            "Mounts": self.mounts[self.service],
            "HostConfig": {"CapAdd": ["NET_BIND_SERVICE"] if self.service == "web" else []},
            "State": {"Health": {"Status": "healthy"}},
        }]).encode()

    def reject(self, function, *args):
        with self.assertRaises(smoke.SmokeError) as error:
            function(*args)
        self.assertFalse(self.token.decode() in str(error.exception))
        self.assertFalse(self.db_password.decode() in str(error.exception))

    def test_authorization_header_decodes_bytes_token(self):
        self.assertEqual(
            smoke.authorization_header(self.token),
            "Bearer " + self.token.decode("ascii"),
        )

    def test_first_and_recreated_logs_fail_closed_on_either_stream(self):
        for first in (True, False):
            for service in ("host", "web", "db"):
                for stream in (0, 1):
                    with self.subTest(first=first, service=service, stream=stream):
                        self.logs = {"host": [self.notice if first else b"", b""],
                                     "web": [b"", b""], "db": [b"", b""]}
                        smoke.check_logs(self.compose, self.token, self.db_password, first)
                        self.logs[service][stream] += b"Authorization: Bearer " + self.token
                        self.reject(smoke.check_logs, self.compose, self.token, self.db_password, first)

    def test_database_credentials_never_appear_in_logs(self):
        url = b"postgresql://user:" + self.db_password + b"@db:5432/example"
        for first in (True, False):
            for service in ("host", "web", "db"):
                for stream, leak in enumerate((self.db_password, url)):
                    with self.subTest(first=first, service=service, stream=stream):
                        self.logs = {"host": [self.notice if first else b"", b""],
                                     "web": [b"", b""], "db": [b"", b""]}
                        self.logs[service][stream] += leak
                        self.reject(smoke.check_logs, self.compose, self.token, self.db_password, first)

    def test_notice_and_disclosure_must_both_be_present_only_once(self):
        for bad in (b"", self.token, self.notice * 2, self.notice.replace(self.token, b"leak=" + self.token)):
            self.logs = {"host": [bad, b""]}
            self.reject(smoke.check_logs, self.compose, self.token, self.db_password, True)

    def test_inspect_and_mount_isolation(self):
        with patch("smoke_stack.subprocess.check_output", self.inspect):
            args = self.compose, {}, "test", self.token
            smoke.check_containers(*args)
            for name in self.mounts:
                for mount in ({"Name": "test_artifacts", "Destination": "/elsewhere"},
                              {"Destination": "/artifacts"}):
                    self.mounts[name].append(mount)
                    self.reject(smoke.check_containers, *args)
                    self.mounts[name].pop()
                self.environment[name].append("OTHER=" + self.token.decode())
                self.reject(smoke.check_containers, *args)
                self.environment[name].clear()
            for name in ("web", "db"):
                self.mounts[name].append({**self.state, "Destination": "/elsewhere"})
                self.reject(smoke.check_containers, *args)
                self.mounts[name].clear()
            self.mounts["host"].clear()
            self.reject(smoke.check_containers, *args)

    def test_web_cap_add_accepts_docker_cap_prefix_and_rejects_extra_caps(self):
        def inspect_caps(web_caps):
            def _inspect(args, **kwargs):
                self.assertEqual(args[:2], ["docker", "inspect"])
                return json.dumps([{
                    "Config": {"Env": self.environment[self.service]},
                    "Mounts": self.mounts[self.service],
                    "HostConfig": {"CapAdd": web_caps if self.service == "web" else []},
                    "State": {"Health": {"Status": "healthy"}},
                }]).encode()
            return _inspect

        args = self.compose, {}, "test", self.token
        for valid in (["NET_BIND_SERVICE"], ["CAP_NET_BIND_SERVICE"]):
            with patch("smoke_stack.subprocess.check_output", inspect_caps(valid)):
                smoke.check_containers(*args)
        for invalid in ([], ["CAP_NET_BIND_SERVICE", "CAP_SYS_ADMIN"]):
            with patch("smoke_stack.subprocess.check_output", inspect_caps(invalid)):
                self.reject(smoke.check_containers, *args)
