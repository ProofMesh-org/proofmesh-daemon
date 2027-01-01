"""Exercise cancellation of a disposable stack without a Docker daemon."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
import signal
from subprocess import CompletedProcess
import unittest
from unittest.mock import Mock, patch

import smoke_stack as smoke


class SmokeShutdownTests(unittest.TestCase):
    def setUp(self):
        # A missing handler should fail the test, never terminate the test runner.
        for sig in (signal.SIGTERM, signal.SIGINT):
            self.addCleanup(signal.signal, sig, signal.signal(sig, self.unhandled))

    def unhandled(self, signum, frame):
        self.fail(f"unhandled signal {signum}")

    def tearDown(self):
        for sig in (signal.SIGTERM, signal.SIGINT):
            self.assertEqual(signal.getsignal(sig), self.unhandled)

    def test_term_during_start_cleans_up_the_same_project_despite_second_stop(self):
        commands = []
        projects = set()

        def docker(args, **kwargs):
            index = args.index("-p") + 1
            projects.add(args[index])
            command = args[index + 1:]
            if command[0] == "up":
                commands.append("up")
                signal.raise_signal(signal.SIGTERM)
                self.fail("startup continued after SIGTERM")
            if command[0] == "down":
                self.assertEqual(command, ["down", "--volumes"])
                self.assertTrue(kwargs["start_new_session"])
                self.assertEqual(kwargs["timeout"], 60)
                signal.raise_signal(signal.SIGINT)
            commands.append(command[0])
            return CompletedProcess(args, 0, b"", b"")

        env = {"PROOFMESH_HOST_IMAGE": "test:host", "PROOFMESH_WEB_IMAGE": "test:web"}
        pins = json.loads((smoke.ROOT / "release-pins.json").read_text(encoding="utf-8"))
        output = ["unix:///fake.sock", pins["engine_commit"].encode(), pins["web_commit"].encode()]
        stdout = StringIO()
        with patch.dict(os.environ, env, clear=True), redirect_stdout(stdout), \
                patch.object(smoke.subprocess, "check_output", side_effect=output), \
                patch.object(smoke.subprocess, "run", side_effect=docker), \
                self.assertRaises(SystemExit) as stopped:
            smoke.main()

        self.assertEqual(stopped.exception.code, 128 + signal.SIGTERM)
        self.assertEqual(commands, ["pull", "up", "down"])
        self.assertEqual(len(projects), 1)
        self.assertRegex(projects.pop(), r"^pm-smoke-[0-9a-f]+$")
        self.assertNotIn("passed", stdout.getvalue())

    def test_first_interrupt_during_cleanup_is_deferred_until_down_returns(self):
        finished = []

        def cleanup(*args, **kwargs):
            signal.raise_signal(signal.SIGINT)
            finished.append(True)

        with self.assertRaises(SystemExit) as stopped:
            with smoke.disposable_stack("fixture", cleanup):
                pass
        self.assertTrue(finished)
        self.assertEqual(stopped.exception.code, 128 + signal.SIGINT)

    def test_cleanup_failure_preserves_an_earlier_error_or_stop(self):
        cleanup = Mock(side_effect=smoke.SmokeError("cleanup failed"))
        stderr = StringIO()
        with redirect_stderr(stderr):
            with self.assertRaisesRegex(smoke.SmokeError, "startup failed"):
                with smoke.disposable_stack("fixture", cleanup):
                    raise smoke.SmokeError("startup failed")
            with self.assertRaises(SystemExit) as stopped:
                with smoke.disposable_stack("fixture", cleanup):
                    signal.raise_signal(signal.SIGTERM)
        self.assertEqual(stopped.exception.code, 128 + signal.SIGTERM)
        self.assertEqual(stderr.getvalue().splitlines(), ["fixture cleanup failed"] * 2)

    def test_successful_run_still_cleans_up_once(self):
        cleanup = Mock()
        with smoke.disposable_stack("fixture", cleanup):
            cleanup.assert_not_called()
        cleanup.assert_called_once_with("cleanup", "down", "--volumes", timeout=60,
                                        start_new_session=True)

    def test_cleanup_failure_alone_fails_the_run(self):
        cleanup = Mock(side_effect=smoke.SmokeError("cleanup failed"))
        with self.assertRaisesRegex(smoke.SmokeError, "cleanup failed"):
            with smoke.disposable_stack("fixture", cleanup):
                pass
