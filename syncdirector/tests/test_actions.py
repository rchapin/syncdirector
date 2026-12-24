# This software is released under the Revised BSD License.
# See LICENSE for details
#
# Copyright (c) 2019, Ryan Chapin, https//:www.ryanchapin.com
# All rights reserved.

import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import unittest
import uuid
from typing import Callable, List
from unittest import mock

import structlog
from prometheus_client import REGISTRY
from structlog.testing import capture_logs

from syncdirector.lib import actions
from syncdirector.lib.actions import ActionRunner, ActionStatus, group_alive
from syncdirector.lib.logging import LogStreamer

INSTANCE_ID = "test-instance"
KILL_GRACE = 2


def wait_for(condition: Callable[[], bool], timeout: float = 5) -> bool:
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)
    return True


class ActionRunnerTest(unittest.TestCase):

    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="syncdirector-actions-test-")
        self.addCleanup(shutil.rmtree, self.tmp_dir, ignore_errors=True)
        self.job_id = f"job-{uuid.uuid4().hex[:8]}"
        self.shutdown = threading.Event()
        self.runner = ActionRunner(
            structlog.get_logger("actions-test"), INSTANCE_ID, KILL_GRACE, self.shutdown
        )
        self.pgids: List[int] = []
        self.addCleanup(self.kill_groups)

    def kill_groups(self) -> None:
        for pgid in self.pgids:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def run_action(self, command: str, action_id: str = "a1"):
        with capture_logs() as logs:
            result = self.runner.run(self.job_id, action_id, command, "T1")
        starts = [e for e in logs if e.get("event") == "action start"]
        if starts:
            self.pgids.append(starts[0]["pgid"])
        return result, logs

    def run_in_thread(self, command: str):
        """Runs the action in a thread; returns the thread, the result holder, and its pgid."""
        holder = {}

        def target():
            holder["result"], holder["logs"] = self.run_action(command)

        thread = threading.Thread(target=target)
        thread.start()
        self.assertTrue(wait_for(lambda: self.runner.proc is not None))
        pgid = self.runner.proc.pid
        self.pgids.append(pgid)
        return thread, holder, pgid

    def failures(self, reason: str, action_id: str = "a1") -> float:
        value = REGISTRY.get_sample_value(
            "syncdirector_action_failures_total",
            dict(instance_id=INSTANCE_ID, job_id=self.job_id, action_id=action_id, reason=reason),
        )
        return 0 if value is None else value

    def running_since(self, action_id: str = "a1"):
        return REGISTRY.get_sample_value(
            "syncdirector_action_running_since_seconds",
            dict(instance_id=INSTANCE_ID, job_id=self.job_id, action_id=action_id),
        )

    # Cases --------------------------------------------------------------------

    def test_exit_codes(self):
        cases = [("true", ActionStatus.SUCCEEDED, 0), ("true && exit 3", ActionStatus.FAILED, 3)]
        cases += [("false || exit 0", ActionStatus.SUCCEEDED, 0), ("exit 3", ActionStatus.FAILED, 3)]
        for command, status, returncode in cases:
            with self.subTest(msg=command):
                result, _ = self.run_action(command, action_id="exit")
                self.assertEqual(status, result.status)
                self.assertEqual(returncode, result.returncode)
        self.assertEqual(2, self.failures("exit_code", "exit"))

    def test_output_from_both_streams_is_logged(self):
        with capture_logs() as logs:
            result = self.runner.run(self.job_id, "a1", "echo out; echo '  err' >&2", "T1")
            self.assertEqual(ActionStatus.SUCCEEDED, result.status)
            self.assertTrue(
                wait_for(lambda: len([e for e in logs if e.get("component")]) == 2)
            )
        lines = {(e["component"], e["event"]) for e in logs if e.get("component")}
        self.assertEqual({("stdout", "out"), ("stderr", "  err")}, lines)

    def test_invalid_utf8_and_lots_of_output(self):
        command = r"printf '\377\n'; head -c 200000 /dev/zero | tr '\0' x; exit 4"
        with capture_logs() as logs:
            result = self.runner.run(self.job_id, "a1", command, "T1")
            self.assertEqual((ActionStatus.FAILED, 4), (result.status, result.returncode))
            self.assertTrue(wait_for(lambda: len([e for e in logs if e.get("component")]) >= 4))
        events = [e["event"] for e in logs if e.get("component") == "stdout"]
        self.assertEqual("�", events[0])
        self.assertEqual(200000, sum(len(e) for e in events[1:]))

    def test_kill_on_shutdown_with_children(self):
        thread, holder, pgid = self.run_in_thread("sh -c 'sleep 600 & sleep 600'")
        self.shutdown.set()
        thread.join(timeout=KILL_GRACE + actions.KILL_WAIT + 5)
        self.assertEqual(ActionStatus.SHUTDOWN, holder["result"].status)
        self.assertFalse(group_alive(pgid))
        self.assertIsNone(self.runner.proc)
        # A kill on shutdown is not an action failure.
        self.assertEqual(0, self.failures("exit_code"))

    def test_kill_escalates_to_sigkill(self):
        thread, holder, pgid = self.run_in_thread("trap '' TERM; sleep 600")
        start = time.monotonic()
        self.shutdown.set()
        thread.join(timeout=KILL_GRACE + actions.KILL_WAIT + 5)
        self.assertLess(time.monotonic() - start, KILL_GRACE + actions.KILL_WAIT)
        self.assertEqual(ActionStatus.SHUTDOWN, holder["result"].status)
        self.assertFalse(group_alive(pgid))

    def test_child_outlives_the_leader(self):
        # bash dies on TERM at once; the child takes 1.5 s to handle it.
        thread, holder, pgid = self.run_in_thread(
            "sh -c 'trap \"sleep 1.5; exit 0\" TERM; sleep 600 & wait' & wait"
        )
        time.sleep(0.3)
        start = time.monotonic()
        self.shutdown.set()
        thread.join(timeout=KILL_GRACE + actions.KILL_WAIT + 5)
        # The action is reported stopped only once the child is gone.
        self.assertGreaterEqual(time.monotonic() - start, 1.4)
        self.assertEqual(ActionStatus.SHUTDOWN, holder["result"].status)
        self.assertFalse(group_alive(pgid))

    def test_unknown_outcome(self):
        with mock.patch.object(actions, "KILL_WAIT", 0), mock.patch.object(
            actions, "group_alive", return_value=True
        ):
            thread, holder, pgid = self.run_in_thread("sleep 600")
            self.runner.kill_grace = 0
            self.shutdown.set()
            thread.join(timeout=5)
        self.assertEqual(ActionStatus.UNKNOWN, holder["result"].status)
        # The group may still have members, so it stays recorded for the second signal.
        self.assertIsNotNone(self.runner.proc)

    def test_exception_after_start(self):
        calls = {"n": 0}
        real_wait = self.shutdown.wait

        def wait(timeout=None):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("injected")
            return real_wait(timeout)

        with self.subTest(msg="group emptied by the kill"):
            with mock.patch.object(self.shutdown, "wait", side_effect=wait):
                with self.assertRaises(RuntimeError):
                    self.run_action("sleep 600")
            self.assertIsNone(self.runner.proc)

        with self.subTest(msg="group never empty"):
            calls["n"] = 0
            with mock.patch.object(self.shutdown, "wait", side_effect=wait), mock.patch.object(
                actions, "KILL_WAIT", 0
            ), mock.patch.object(actions, "group_alive", return_value=True):
                self.runner.kill_grace = 0
                result, _ = self.run_action("sleep 600")
            self.assertEqual(ActionStatus.UNKNOWN, result.status)

    def test_exception_from_the_start_log(self):
        logger = mock.Mock()

        def info(event, **kwargs):
            if event == "action start":
                self.pgids.append(kwargs["pgid"])
                raise RuntimeError("injected")

        logger.bind.return_value.info.side_effect = info
        self.runner.logger = logger
        with self.assertRaises(RuntimeError):
            self.runner.run(self.job_id, "a1", "sleep 600", "T1")
        # The group was killed and seen empty before the exception left run().
        self.assertIsNone(self.runner.proc)

    def test_processes_left_after_exit(self):
        pid_file = os.path.join(self.tmp_dir, "child.pid")
        result, logs = self.run_action(f"sleep 600 & echo $! > {pid_file}; exit 0")
        self.assertEqual((ActionStatus.FAILED, "left_processes"), (result.status, result.reason))
        self.assertEqual(1, self.failures("left_processes"))
        with open(pid_file) as fh:
            child = int(fh.read())
        # The child was killed before the result was returned.
        self.assertFalse(os.path.exists(f"/proc/{child}") and self.is_alive(child))
        self.assertIsNone(self.runner.proc)

    def is_alive(self, pid: int) -> bool:
        with open(f"/proc/{pid}/stat") as fh:
            return fh.read().split()[2] != "Z"

    def test_process_that_leaves_the_group_and_holds_stdout(self):
        pid_file = os.path.join(self.tmp_dir, "setsid.pid")
        start = time.monotonic()
        # The child writes its pid only after setsid has taken it out of the group.
        result, _ = self.run_action(
            f"setsid sh -c 'echo $$ > {pid_file}; exec sleep 600' & "
            f"while [ ! -s {pid_file} ]; do sleep 0.01; done"
        )
        with open(pid_file) as fh:
            pid = int(fh.read())
        self.addCleanup(lambda: subprocess.run(["kill", "-9", str(pid)]))
        self.assertEqual(ActionStatus.SUCCEEDED, result.status)
        self.assertLess(time.monotonic() - start, 5)

    def test_start_error(self):
        with mock.patch.object(actions.subprocess, "Popen", side_effect=OSError("injected")):
            result, _ = self.run_action("true")
        self.assertEqual((ActionStatus.FAILED, "start_error"), (result.status, result.reason))
        self.assertEqual(1, self.failures("start_error"))

    def test_action_running_since(self):
        thread, holder, _ = self.run_in_thread("sleep 600")
        before = time.time()
        self.assertTrue(wait_for(lambda: self.running_since() is not None))
        self.assertLessEqual(self.running_since(), before)
        self.shutdown.set()
        thread.join(timeout=10)
        self.assertIsNone(self.running_since())


class LogStreamerTest(unittest.TestCase):

    def lines(self, *writes: str) -> List[str]:
        with capture_logs() as logs:
            streamer = LogStreamer(structlog.get_logger("streamer-test"), "stdout")
            for w in writes:
                streamer.write(w)
            streamer.flush()
        return [e["event"] for e in logs]

    def test_line_splitting(self):
        self.assertEqual(["10%", "20%", "done"], self.lines("10%\r20%\r", "done\n"))
        self.assertEqual(["a", "b"], self.lines("a\r\nb\r\n"))
        self.assertEqual(["  indented", "partial"], self.lines("  indented  \n", "part", "ial"))
        self.assertEqual([], self.lines("\n\n \r\n"))

    def test_long_line_is_logged_in_pieces(self):
        max_line = LogStreamer.MAX_LINE
        actual = self.lines("x" * (max_line * 2 + 10))
        self.assertEqual([max_line, max_line, 10], [len(line) for line in actual])
