"""Boundary cases for Host console configuration and private token publication."""

import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

from bootstrap_support import BOOTSTRAP


class ConsoleConfigTests(unittest.TestCase):
    def test_malformed_or_zero_ports_leave_the_console_address_unresolved(self):
        for port in ("http", "-1", "+80", " 80", "80\n", "80/tcp", "000"):
            with self.subTest(port=port), mock.patch.dict(
                os.environ, {"PROOFMESH_PORT": port}, clear=True
            ):
                self.assertIsNone(BOOTSTRAP._console_base_url())

    def test_empty_settings_use_standalone_defaults(self):
        env = {f"PROOFMESH_{key}": "" for key in ("PUBLIC_URL", "ORIGIN", "BIND", "PORT")}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(BOOTSTRAP._console_base_url(), "http://127.0.0.1:8788")

    def test_empty_public_url_falls_back_to_origin_before_parsing_bad_port(self):
        env = {
            "PROOFMESH_PUBLIC_URL": "",
            "PROOFMESH_ORIGIN": "https://console.example",
            "PROOFMESH_PORT": "invalid",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(BOOTSTRAP._console_base_url(), env["PROOFMESH_ORIGIN"])


class BootstrapFileEdgeTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="pm-bootstrap-edge-")
        self.addCleanup(directory.cleanup)
        self.state = Path(directory.name) / "state"
        self.state.mkdir(mode=0o700)
        self.path = self.state / "host.token"

    def test_invalid_state_paths_are_rejected_before_creation(self):
        for path in (Path("relative"), Path("/"), self.state / ".." / "other"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                BOOTSTRAP.validate_state_path(path)

    def test_size_limit_includes_the_trailing_newline(self):
        token = "x" * 8191
        self.path.write_bytes((token + "\n").encode())
        self.path.chmod(0o600)
        self.assertEqual(BOOTSTRAP.read_host_token(self.state), token)

        oversized = (token + "x\n").encode()
        self.path.write_bytes(oversized)
        with self.assertRaisesRegex(ValueError, "exceeds 8192 bytes"):
            BOOTSTRAP.ensure_host_token(self.state)
        self.assertEqual(self.path.read_bytes(), oversized)

    def test_reader_rejects_extra_directory_bits_without_repair(self):
        self.path.write_bytes(b"existing\n")
        self.path.chmod(0o600)
        for mode in (0o710, 0o701, 0o1700):
            with self.subTest(mode=oct(mode)):
                self.state.chmod(mode)
                with self.assertRaises(PermissionError):
                    BOOTSTRAP.read_host_token(self.state)
                self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), mode)
                self.assertEqual(BOOTSTRAP.ensure_host_token(self.state), (self.path, None))
                self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o700)

    def test_only_bootstrap_repairs_extra_token_bits(self):
        self.path.write_bytes(b"existing\n")
        for mode in (0o620, 0o601, 0o4600):
            with self.subTest(mode=oct(mode)):
                self.path.chmod(mode)
                with self.assertRaisesRegex(ValueError, "mode 0600"):
                    BOOTSTRAP.read_host_token(self.state)
                self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), mode)
                self.assertEqual(BOOTSTRAP.ensure_host_token(self.state), (self.path, None))
                self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
                self.assertEqual(BOOTSTRAP.read_host_token(self.state), "existing")

    def test_replace_publishes_the_complete_private_file_in_one_step(self):
        real_replace = os.replace

        def check_publish(src, dst, **kwargs):
            temporary = self.state / src
            self.assertFalse(self.path.exists())
            self.assertEqual(temporary.read_bytes(), b"fixture-token\n")
            before = temporary.stat()
            self.assertEqual(stat.S_IMODE(before.st_mode), 0o600)
            real_replace(src, dst, **kwargs)
            self.assertTrue(os.path.samestat(before, self.path.stat()))
            self.assertFalse(temporary.exists())

        with mock.patch.object(BOOTSTRAP.secrets, "token_urlsafe", return_value="fixture-token"), \
                mock.patch.object(BOOTSTRAP.os, "replace", side_effect=check_publish) as publish:
            self.assertEqual(BOOTSTRAP.ensure_host_token(self.state), (self.path, "fixture-token"))
        publish.assert_called_once()
        self.assertEqual(list(self.state.iterdir()), [self.path])

    def test_exhausted_temporary_names_leave_existing_file_untouched(self):
        other = self.state / ".host.token.taken.tmp"
        other.write_bytes(b"keep")
        with mock.patch.object(BOOTSTRAP.secrets, "token_hex", return_value="taken") as suffix:
            with self.assertRaises(FileExistsError):
                BOOTSTRAP.ensure_host_token(self.state)
        self.assertEqual(suffix.call_count, 10)
        self.assertEqual(list(self.state.iterdir()), [other])
        self.assertEqual(other.read_bytes(), b"keep")


if __name__ == "__main__":
    unittest.main()
