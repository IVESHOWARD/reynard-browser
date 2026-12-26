#!/usr/bin/env python3
"""Tests for bounded Gecko build chunks and safe checkpoint creation."""

import importlib.util
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).with_name("build_gecko.py")
SPEC = importlib.util.spec_from_file_location("build_gecko", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class FakeBuild:
    pid = 4242

    def __init__(self, result=0, timeout=False):
        self.result = result
        self.timeout = timeout
        self.wait_args = None

    def wait(self, timeout=None):
        self.wait_args = timeout
        if self.timeout:
            raise subprocess.TimeoutExpired("gecko-build", timeout)
        return self.result

    def poll(self):
        return self.result


class GeckoBuildChunkTests(unittest.TestCase):
    def _environment(self, output, *, started="0", final="false", resume="false"):
        return {
            "GECKO_RESUME": resume,
            "GECKO_VARIANT": "standard",
            "GECKO_FINAL_STAGE": final,
            "JOB_STARTED": started,
            "GITHUB_OUTPUT": str(output),
        }

    def test_normal_completion_does_not_emit_checkpoint(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "out"
            process = FakeBuild()
            with patch.dict(os.environ, self._environment(output), clear=True), \
                 patch.object(MODULE.subprocess, "Popen", return_value=process), \
                 patch.object(MODULE.time, "time", return_value=1_000):
                self.assertEqual(MODULE.main(), 0)
            self.assertEqual(process.wait_args, 17_900)
            self.assertFalse(output.exists())

    def test_safe_deadline_stops_build_and_emits_checkpoint_marker(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "out"
            process = FakeBuild(timeout=True)
            with patch.dict(os.environ, self._environment(output), clear=True), \
                 patch.object(MODULE.subprocess, "Popen", return_value=process), \
                 patch.object(MODULE, "stop") as stop, \
                 patch.object(MODULE.time, "time", return_value=18_899):
                self.assertEqual(MODULE.main(), 0)
            stop.assert_called_once_with(process)
            self.assertEqual(process.wait_args, 1)
            self.assertEqual(output.read_text(), "timed_out=true\n")

    def test_checkpoint_buffer_fits_the_declared_hosted_runner_limit(self):
        text = Path(__file__).parents[1].joinpath("build-gecko.yml").read_text()
        timeout = int(re.search(r"^    timeout-minutes:\s*(\d+)$", text, re.MULTILINE)[1])
        self.assertEqual(timeout, MODULE.JOB_TIME_LIMIT // 60)
        self.assertEqual(MODULE.JOB_TIME_LIMIT, 360 * 60)
        self.assertEqual(MODULE.CHECKPOINT_TIME, 45 * 60)
        self.assertIn("runs-on: xcode-27", text)

    def test_rejected_checkpoint_keeps_or_rebuilds_pinned_source(self):
        text = Path(__file__).parents[1].joinpath("build-gecko.yml").read_text()
        self.assertIn(
            'echo "::warning::Gecko checkpoint environment changed; keeping the clean pinned source checkout."',
            text,
        )
        self.assertIn("reset_required=true", text)
        self.assertIn("git -C engine/firefox reset --hard", text)
        self.assertIn("git -C engine/firefox clean -fdx", text)
        self.assertIn("./tools/development/apply-patches.sh", text)

    def test_final_stage_waits_without_using_the_checkpoint_deadline(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "out"
            process = FakeBuild()
            env = self._environment(output, started="0", final="true", resume="true")
            with patch.dict(os.environ, env, clear=True), \
                 patch.object(MODULE.subprocess, "Popen", return_value=process), \
                 patch.object(MODULE.time, "time", return_value=18_899):
                self.assertEqual(MODULE.main(), 0)
            self.assertIsNone(process.wait_args)
            self.assertFalse(output.exists())

    def test_resume_uses_mach_build(self):
        with patch.dict(os.environ, {"GECKO_RESUME": "true", "GECKO_VARIANT": "standard"}, clear=True):
            self.assertEqual(MODULE.build_command(), ["./engine/firefox/mach", "build"])

    def test_process_exit_race_does_not_block_checkpointing(self):
        process = FakeBuild()
        with patch.object(MODULE.os, "killpg", side_effect=ProcessLookupError):
            self.assertIsNone(MODULE.stop(process))

    def test_signal_permission_failure_does_not_allow_checkpoint(self):
        process = FakeBuild()
        with patch.object(MODULE.time, "monotonic", return_value=0), \
             patch.object(MODULE.os, "killpg", side_effect=[None, PermissionError]), \
             self.assertRaises(PermissionError):
            MODULE.stop(process)

    def test_sigkill_is_reaped_before_checkpointing(self):
        process = FakeBuild()
        with patch.object(MODULE, "SHUTDOWN_GRACE", 0), \
             patch.object(MODULE, "KILL_REAP_GRACE", 1), \
             patch.object(MODULE.time, "monotonic", side_effect=[0, 0, 0, 0]), \
             patch.object(MODULE.os, "killpg", side_effect=[None, None, ProcessLookupError]) as kill:
            self.assertIsNone(MODULE.stop(process))
        self.assertEqual(kill.call_args_list, [
            unittest.mock.call(process.pid, MODULE.signal.SIGTERM),
            unittest.mock.call(process.pid, MODULE.signal.SIGKILL),
            unittest.mock.call(process.pid, 0),
        ])

    def test_surviving_process_group_refuses_checkpoint(self):
        process = FakeBuild()
        with patch.object(MODULE, "SHUTDOWN_GRACE", 0), \
             patch.object(MODULE, "KILL_REAP_GRACE", 1), \
             patch.object(MODULE.time, "monotonic", side_effect=[0, 0, 0, 0, 2]), \
             patch.object(MODULE.time, "sleep"), \
             patch.object(MODULE.os, "killpg"), \
             self.assertRaisesRegex(SystemExit, "refusing an unsafe checkpoint"):
            MODULE.stop(process)


if __name__ == "__main__":
    unittest.main()
