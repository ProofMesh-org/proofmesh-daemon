"""Exercise the host journal in temporary directories without Docker."""

import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pmev.staging import transaction


def manifest(n):
    daemon, upstream = f"{2*n:040x}", f"{2*n+1:040x}"
    suffix = f"{upstream}-r{n}-1"
    return {
        "schema_version": 1, "source": "dev-push",
        "daemon_commit": daemon,
        "tested_checkout": daemon,
        "upstream_commit": upstream,
        "platform": "linux/amd64",
        "run_id": str(n),
        "run_number": str(n),
        "run_attempt": "1",
        "runtime_digest": "a" * 64,
        "compatibility_digest": "b" * 64,
        "archive_sha256": f"{n:064x}",
        "images": [
            {"tag": f"proofmesh-daemon:pmev-server-{suffix}", "id": f"sha256:{2*n:064x}"},
            {"tag": f"proofmesh-local/pmev-worker:{suffix}", "id": f"sha256:{2*n+1:064x}"},
        ],
    }


class FakeStack:
    def __init__(self):
        self.calls = []
        self.fail = set()  # (method, target run number)

    def _record(self, method, release):
        call = method, int(release["run_number"])
        self.calls.append(call)
        if call in self.fail:
            raise RuntimeError(f"injected {method} failure")

    def preflight(self, current, candidate):
        self._record("preflight", candidate)

    def prepare_recovery(self, current, pending):
        self._record("prepare_recovery", pending)

    def apply(self, manifest):
        self._record("apply", manifest)

    def verify(self, manifest):
        self._record("verify", manifest)


@unittest.skipUnless(os.name == "posix", "staging journal requires POSIX flock")
class TransactionTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.stack = FakeStack()

    def test_adoption_requires_healthy_baseline_and_never_overwrites(self):
        with self.assertRaises(FileNotFoundError):
            transaction.current(self.root)
        self.assertEqual(transaction.deploy(self.root, manifest(2), self.stack), 10)
        self.assertEqual(transaction.recover(self.root, self.stack), 10)
        self.stack.fail = {("verify", 1)}
        self.assertEqual(transaction.adopt(self.root, manifest(1), self.stack), 10)
        self.assertFalse((self.root / "state.json").exists())
        self.stack.fail.clear()
        self.assertEqual(transaction.adopt(self.root, manifest(1), self.stack), 0)
        self.assertEqual(transaction.adopt(self.root, manifest(2), self.stack), 10)
        self.assertEqual(transaction.current(self.root), manifest(1))
        self.assertEqual(self.stack.calls, [("verify", 1), ("verify", 1)])

    def test_adopt_then_keep_last_verified_release(self):
        self.assertEqual(transaction.adopt(self.root, manifest(1), self.stack), 0)
        self.assertEqual(self.stack.calls, [("verify", 1)])
        state = transaction._read(self.root)
        self.assertEqual(state["current"], manifest(1))
        self.assertIsNone(state["previous"])
        self.assertIsNone(state["pending"])

        for n in (2, 3):
            self.stack.calls.clear()
            self.assertEqual(transaction.deploy(self.root, manifest(n), self.stack), 0)
            self.assertEqual(self.stack.calls, [
                ("preflight", n), ("verify", n - 1), ("apply", n), ("verify", n),
            ])
            state = transaction._read(self.root)
            self.assertEqual(state["current"], manifest(n))
            self.assertEqual(state["previous"], manifest(n - 1))
            self.assertIsNone(state["pending"])
            self.assertIsNone(state["failed"])
            self.assertFalse(state["frozen"])

    def test_version_and_digest_guards(self):
        self.assertEqual(transaction.adopt(self.root, manifest(10), self.stack), 0)
        self.stack.calls.clear()
        for case, candidate in (
            ("downgrade", manifest(9)),
            ("same run, different archive", dict(manifest(10), archive_sha256="c" * 64)),
            ("runtime drift", dict(manifest(11), runtime_digest="c" * 64)),
            ("storage drift", dict(manifest(11), compatibility_digest="c" * 64)),
        ):
            with self.subTest(case=case):
                self.assertEqual(transaction.deploy(self.root, candidate, self.stack), 10)
                self.assertEqual(self.stack.calls, [])

        self.assertEqual(transaction.deploy(self.root, manifest(10), self.stack), 0)
        self.assertEqual(self.stack.calls, [("verify", 10)])
        self.assertEqual(transaction.deploy(self.root, manifest(11), self.stack), 0)

    def test_preflight_or_old_health_failure_leaves_the_baseline_untouched(self):
        self.assertEqual(transaction.adopt(self.root, manifest(1), self.stack), 0)
        path = self.root / "state.json"
        before = path.read_bytes()
        for failure in (("preflight", 2), ("verify", 1)):
            self.stack.fail = {failure}
            self.assertEqual(transaction.deploy(self.root, manifest(2), self.stack), 10)
            self.assertEqual(self.stack.calls[-1], failure)
            self.assertEqual(path.read_bytes(), before)
        self.assertNotIn(("apply", 2), self.stack.calls)

    def test_failed_candidate_restores_baseline_and_blocks_retry(self):
        for stage in ("apply", "verify"):
            with self.subTest(stage=stage):
                state = self.root / stage
                state.mkdir()
                self.assertEqual(transaction.adopt(state, manifest(1), self.stack), 0)
                self.stack.calls.clear()
                self.stack.fail = {(stage, 2)}
                self.assertEqual(transaction.deploy(state, manifest(2), self.stack), 20)
                expected = [("preflight", 2), ("verify", 1), ("apply", 2)]
                if stage == "verify":
                    expected.append(("verify", 2))
                expected.extend([("prepare_recovery", 2), ("apply", 1), ("verify", 1)])
                self.assertEqual(self.stack.calls, expected)

                self.stack.fail.clear()
                self.stack.calls.clear()
                self.assertEqual(transaction.deploy(state, manifest(2), self.stack), 10)
                self.assertEqual(self.stack.calls, [])
                self.assertEqual(transaction.deploy(state, manifest(3), self.stack), 0)
                self.assertIn(("verify", 1), self.stack.calls)

    def test_failed_restore_freezes_deploy_until_verified_manual_recovery(self):
        def assert_frozen():
            self.stack.fail.clear()
            self.stack.calls.clear()
            self.assertEqual(transaction.deploy(self.root, manifest(3), self.stack), 30)
            self.assertEqual(self.stack.calls, [])

        self.assertEqual(transaction.adopt(self.root, manifest(1), self.stack), 0)
        self.stack.fail = {("verify", 2), ("apply", 1)}
        self.assertEqual(transaction.deploy(self.root, manifest(2), self.stack), 30)
        self.assertEqual(self.stack.calls[-2:], [("prepare_recovery", 2), ("apply", 1)])
        assert_frozen()

        self.stack.fail = {("verify", 1)}
        self.assertEqual(transaction.recover(self.root, self.stack), 30)
        self.assertEqual(self.stack.calls[-2:], [("apply", 1), ("verify", 1)])
        assert_frozen()

        self.assertEqual(transaction.recover(self.root, self.stack), 0)
        self.assertEqual(self.stack.calls[-2:], [("apply", 1), ("verify", 1)])
        self.assertEqual(transaction.deploy(self.root, manifest(2), self.stack), 10)
        self.assertEqual(transaction.deploy(self.root, manifest(3), self.stack), 0)

    def test_apply_timeout_freezes_until_recovery_preconditions_are_met(self):
        self.assertEqual(transaction.adopt(self.root, manifest(1), self.stack), 0)

        def timeout(_):
            replace.side_effect = OSError("disk full")
            raise TimeoutError

        with (
            patch.object(transaction.os, "replace", wraps=os.replace) as replace,
            patch.object(self.stack, "apply", side_effect=timeout) as apply,
        ):
            self.assertEqual(transaction.deploy(self.root, manifest(2), self.stack), 30)
            apply.assert_called_once_with(manifest(2))
            replace.assert_called_once()
        self.assertTrue(transaction._read(self.root)["frozen"])
        self.assertEqual(transaction.current(self.root), manifest(1))
        self.assertEqual(transaction.deploy(self.root, manifest(3), self.stack), 30)
        self.stack.fail = {("prepare_recovery", 2)}
        self.assertEqual(transaction.recover(self.root, self.stack), 30)
        self.assertNotIn(("apply", 1), self.stack.calls)
        self.stack.fail.clear()
        self.assertEqual(transaction.recover(self.root, self.stack), 0)
        self.assertEqual(self.stack.calls[-2:], [("apply", 1), ("verify", 1)])

    def test_next_deploy_recovers_interrupted_verification_without_continuing(self):
        self.assertEqual(transaction.adopt(self.root, manifest(1), self.stack), 0)
        with patch.object(self.stack, "verify", side_effect=[None, KeyboardInterrupt]):
            with self.assertRaises(KeyboardInterrupt):
                transaction.deploy(self.root, manifest(2), self.stack)
        self.stack.calls.clear()
        self.assertEqual(transaction.deploy(self.root, manifest(3), self.stack), 20)
        self.assertEqual(self.stack.calls, [("prepare_recovery", 2), ("apply", 1), ("verify", 1)])
        self.assertEqual(transaction.current(self.root), manifest(1))
        self.assertEqual(transaction.deploy(self.root, manifest(2), self.stack), 10)

    @unittest.skipUnless(hasattr(os, "fork"), "needs process isolation")
    def test_process_exit_during_switch_and_again_during_recovery(self):
        self.assertEqual(transaction.adopt(self.root, manifest(1), self.stack), 0)

        def interrupt_apply(expected, operation, *args):
            def crash(release):
                os._exit(77 if release == manifest(expected) else 1)

            pid = os.fork()
            if pid == 0:
                try:
                    # Exit inside apply without unwinding the transaction or lock.
                    self.stack.apply = crash
                    operation(self.root, *args, self.stack)
                finally:
                    os._exit(1)
            self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), 77)
            state = transaction._read(self.root)
            self.assertEqual(state["current"], manifest(1))
            self.assertEqual(state["pending"], manifest(2))
            self.assertTrue(state["frozen"])

        interrupt_apply(2, transaction.deploy, manifest(2))
        interrupt_apply(1, transaction.recover)
        self.stack.calls.clear()
        self.assertEqual(transaction.deploy(self.root, manifest(3), self.stack), 30)
        self.assertEqual(self.stack.calls, [])
        self.assertEqual(transaction.recover(self.root, self.stack), 0)
        self.assertEqual(self.stack.calls, [("prepare_recovery", 2), ("apply", 1), ("verify", 1)])
        state = transaction._read(self.root)
        self.assertIsNone(state["pending"])
        self.assertEqual(state["failed"], manifest(2))
        self.stack.calls.clear()
        self.assertEqual(transaction.recover(self.root, self.stack), 0)
        self.assertEqual(self.stack.calls, [("verify", 1)])

    def test_busy_lock_refuses_changes_until_released(self):
        path = self.root / "state.json"
        with transaction._locked(self.root):
            self.assertEqual(transaction.adopt(self.root, manifest(1), self.stack), 10)
            self.assertFalse(path.exists())
            self.assertEqual(self.stack.calls, [])
        self.assertEqual(transaction.adopt(self.root, manifest(1), self.stack), 0)
        before = path.read_bytes()
        self.stack.calls.clear()
        with transaction._locked(self.root):
            self.assertEqual(transaction.deploy(self.root, manifest(2), self.stack), 10)
            self.assertEqual(transaction.recover(self.root, self.stack), 10)
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(self.stack.calls, [])
        self.assertEqual(transaction.deploy(self.root, manifest(2), self.stack), 0)

    def test_corrupt_state_is_preserved_without_stack_calls(self):
        self.assertEqual(transaction.adopt(self.root, manifest(1), self.stack), 0)
        self.stack.calls.clear()
        path = self.root / "state.json"
        valid = path.read_bytes().strip()
        for case, data in (
            ("truncated", valid[:-1]),
            ("missing fields", b"{}"),
            ("duplicate key", b'{"frozen":false,' + valid[1:]),
        ):
            with self.subTest(case=case):
                path.write_bytes(data)
                self.assertEqual(transaction.deploy(self.root, manifest(2), self.stack), 30)
                self.assertEqual(transaction.recover(self.root, self.stack), 30)
                self.assertIn(transaction.adopt(self.root, manifest(1), self.stack), (10, 30))
                self.assertEqual(self.stack.calls, [])
                self.assertEqual(path.read_bytes(), data)

    def test_pending_replace_failure_preserves_baseline(self):
        self.assertEqual(transaction.adopt(self.root, manifest(1), self.stack), 0)
        journal = self.root / "state.json"
        before = journal.read_bytes()
        with patch.object(transaction.os, "replace", side_effect=OSError("rename failed")) as replace:
            self.assertEqual(transaction.deploy(self.root, manifest(2), self.stack), 10)
        replace.assert_called_once()
        self.assertEqual(journal.read_bytes(), before)
        self.assertFalse(list(self.root.glob(".state-*")))
        self.assertFalse(any(call[0] == "apply" for call in self.stack.calls))

    def test_commit_directory_fsync_failure_does_not_undo_visible_commit(self):
        self.assertEqual(transaction.adopt(self.root, manifest(1), self.stack), 0)
        fsync = os.fsync

        def fail_commit_sync(fd):
            if self.stack.calls[-1] == ("verify", 2) and stat.S_ISDIR(os.fstat(fd).st_mode):
                raise OSError("directory sync failed")
            fsync(fd)

        with patch.object(transaction.os, "fsync", fail_commit_sync):
            self.assertEqual(transaction.deploy(self.root, manifest(2), self.stack), 30)
            self.assertEqual(transaction.recover(self.root, self.stack), 30)
            self.assertEqual(transaction.deploy(self.root, manifest(2), self.stack), 30)
        state = transaction._read(self.root)
        self.assertEqual(state["current"], manifest(2))
        self.assertEqual(state["previous"], manifest(1))
        self.assertIsNone(state["pending"])
        self.assertEqual([c for c in self.stack.calls if c[0] == "apply"], [("apply", 2)])
        self.stack.calls.clear()
        self.assertEqual(transaction.recover(self.root, self.stack), 0)
        self.assertEqual(self.stack.calls, [("verify", 2)])
