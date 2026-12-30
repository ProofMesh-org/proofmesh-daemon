"""Check existing Host credentials, unsafe state paths and concurrent first starts."""

import io
import os
import stat
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

from bootstrap_support import BOOTSTRAP, BOOTSTRAP_PATH


class BootstrapAdversarialTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="pm-bootstrap-adversarial-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.state = self.root / "state"
        self.state.mkdir(mode=0o700)

    def test_old_fixed_temporary_path_is_untouched(self):
        sample = self.root / "harmless-sample"
        sample.write_text("keep me", encoding="utf-8")
        old_temp = self.state / ".host.token.tmp"
        old_temp.symlink_to(sample)
        path, token = BOOTSTRAP.ensure_host_token(self.state)
        self.assertTrue(token)
        self.assertTrue(old_temp.is_symlink())
        self.assertEqual(sample.read_text(encoding="utf-8"), "keep me")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_empty_existing_token_is_rejected_without_change(self):
        token = self.state / "host.token"
        token.touch()
        token.chmod(0o644)
        with self.assertRaises(ValueError):
            BOOTSTRAP.ensure_host_token(self.state)
        self.assertEqual(token.read_bytes(), b"")
        self.assertEqual(token.stat().st_mode & 0o777, 0o644)

    def test_directory_existing_token_is_rejected(self):
        token = self.state / "host.token"
        token.mkdir()
        with self.assertRaises((ValueError, OSError)):
            BOOTSTRAP.ensure_host_token(self.state)
        self.assertTrue(token.is_dir())

    def test_symlink_existing_token_is_rejected_without_touching_target(self):
        target = self.root / "outside"
        target.write_text("untouched", encoding="utf-8")
        target.chmod(0o644)
        (self.state / "host.token").symlink_to(target)
        with self.assertRaises(OSError):
            BOOTSTRAP.ensure_host_token(self.state)
        self.assertEqual(target.read_text(encoding="utf-8"), "untouched")
        self.assertEqual(target.stat().st_mode & 0o777, 0o644)

    def test_parallel_first_start_prints_once_and_keeps_only_token(self):
        self.state.rmdir()
        command = [sys.executable, str(BOOTSTRAP_PATH), "--state-dir", str(self.state)]
        processes = [
            subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            for _ in range(8)
        ]
        outputs = [proc.communicate(timeout=20) for proc in processes]
        self.assertTrue(all(proc.returncode == 0 for proc in processes))
        self.assertFalse(any(stdout for stdout, _ in outputs))
        notices = [stderr for _, stderr in outputs if stderr]
        self.assertEqual(len(notices), 1)
        token = (self.state / "host.token").read_text(encoding="utf-8").strip()
        self.assertEqual(notices[0].splitlines().count(token), 1)
        self.assertEqual(sorted(p.name for p in self.state.iterdir()), ["host.token"])

    def test_existing_opaque_token_is_preserved_without_minting(self):
        path = self.state / "host.token"
        path.write_bytes(b"legacy+custom/=!")
        path.chmod(0o644)
        before = path.stat()
        with mock.patch.object(BOOTSTRAP.secrets, "token_urlsafe") as mint:
            self.assertEqual(BOOTSTRAP.ensure_host_token(self.state), (path, None))
        mint.assert_not_called()
        self.assertEqual(path.read_bytes(), b"legacy+custom/=!")
        self.assertEqual(path.stat().st_ino, before.st_ino)
        self.assertEqual(path.stat().st_mtime_ns, before.st_mtime_ns)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_partial_read_never_returns_a_truncated_token(self):
        path = self.state / "host.token"
        path.write_bytes(b"fixture-token")
        path.chmod(0o600)
        with mock.patch.object(BOOTSTRAP.os, "fdopen", return_value=io.BytesIO(b"fixture")):
            with self.assertRaises(ValueError):
                BOOTSTRAP.read_host_token(self.state)
        self.assertEqual(path.read_bytes(), b"fixture-token")

    def test_bad_contents_are_rejected_without_repair(self):
        path = self.state / "host.token"
        for data in (b" \t\n", b"a\nb", b"a\x00b", b"\xff", b"x\r"):
            with self.subTest(data=data):
                path.write_bytes(data)
                path.chmod(0o644)
                with self.assertRaises(ValueError):
                    BOOTSTRAP.ensure_host_token(self.state)
                self.assertEqual(path.read_bytes(), data)
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o644)

    def test_outer_whitespace_is_rejected_without_repair(self):
        path = self.state / "host.token"
        for data in (b"  legacy-token  \n", b" legacy-token\n", b"legacy-token \n"):
            with self.subTest(data=data):
                path.write_bytes(data)
                path.chmod(0o600)
                with self.assertRaises(ValueError):
                    BOOTSTRAP.ensure_host_token(self.state)
                self.assertEqual(path.read_bytes(), data)
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_existing_read_only_or_executable_token_is_normalized(self):
        path = self.state / "host.token"
        path.write_bytes(b"existing\n")
        for mode in (0o400, 0o700):
            with self.subTest(mode=mode):
                path.chmod(mode)
                self.assertEqual(BOOTSTRAP.ensure_host_token(self.state), (path, None))
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
                self.assertEqual(path.read_bytes(), b"existing\n")

    def test_wrong_owner_is_rejected_before_chmod(self):
        path = self.state / "host.token"
        path.write_bytes(b"existing")
        path.chmod(0o644)
        self.state.chmod(0o755)
        real_stat = os.fstat

        def other_owner(fd):
            info = real_stat(fd)
            if stat.S_IFMT(info.st_mode) == wrong_owner_type:
                fields = list(info)
                fields[stat.ST_UID] = info.st_uid + 1
                return os.stat_result(fields)
            return info

        for wrong_owner_type in (stat.S_IFDIR, stat.S_IFREG):
            with self.subTest(file_type=wrong_owner_type):
                with mock.patch.object(BOOTSTRAP.os, "fstat", other_owner):
                    with self.assertRaises((PermissionError, ValueError)):
                        BOOTSTRAP.ensure_host_token(self.state)
                if wrong_owner_type == stat.S_IFDIR:
                    self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o755)
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o644)
                self.assertEqual(path.read_bytes(), b"existing")

    def test_hardlink_is_rejected_before_chmod(self):
        sample = self.root / "sample"
        sample.write_bytes(b"keep")
        sample.chmod(0o644)
        os.link(sample, self.state / "host.token")
        with self.assertRaises(ValueError):
            BOOTSTRAP.ensure_host_token(self.state)
        self.assertEqual(stat.S_IMODE(sample.stat().st_mode), 0o644)
        self.assertEqual(sample.read_bytes(), b"keep")

    def test_state_symlink_cannot_redirect_chmod(self):
        self.state.chmod(0o755)
        link = self.root / "alias"
        link.symlink_to(self.state)
        with self.assertRaises(OSError):
            BOOTSTRAP.ensure_host_token(link)
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o755)
        self.assertEqual(list(self.state.iterdir()), [])

    def test_restrictive_umask(self):
        self.state.rmdir()
        previous = os.umask(0o777)
        self.addCleanup(os.umask, previous)
        path, token = BOOTSTRAP.ensure_host_token(self.state)
        self.assertTrue(token)
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_colliding_temporary_is_never_reused_or_cleaned_up(self):
        other = self.state / ".host.token.first.tmp"
        other.write_bytes(b"keep")
        with mock.patch.object(BOOTSTRAP.secrets, "token_hex", side_effect=["first", "second"]):
            with mock.patch.object(BOOTSTRAP.os, "replace", side_effect=OSError(5, "I/O")):
                with self.assertRaises(OSError):
                    BOOTSTRAP.ensure_host_token(self.state)
        self.assertEqual(other.read_bytes(), b"keep")
        self.assertEqual(list(self.state.iterdir()), [other])


if __name__ == "__main__":
    unittest.main()
