# This software is released under the Revised BSD License.
# See LICENSE for details
#
# Copyright (c) 2019, Ryan Chapin, https//:www.ryanchapin.com
# All rights reserved.

import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from typing import Any, Dict, List, Optional, Tuple
from unittest import mock

import structlog
from prometheus_client import REGISTRY
from structlog.testing import capture_logs

import syncdirector.lib.metrics as metrics
from syncdirector.lib import config
from syncdirector.lib.enums import JobOutcome
from syncdirector.lib.lock_runner import AttemptResult, LocalRunner, LockRunner, Operation
from syncdirector.lib.lock_scripts import acquire_argv, release_argv
from syncdirector.lib.locks import JobLocks
from syncdirector.tests.lock_script_cases import C2

LOCAL_HOST = "inst.example.com"
INSTANCE_ID = "test-instance"


class LostResultRunner(LocalRunner):
    """Runs the script, then loses its result, for the ops given."""

    def __init__(self, ops: Tuple[Operation, ...], times: Optional[int] = None) -> None:
        self.ops = ops
        self.times = times

    def run(self, op: Operation, argv: List[str]) -> AttemptResult:
        result = super().run(op, argv)
        if op in self.ops and (self.times is None or self.times > 0):
            if self.times is not None:
                self.times -= 1
            return AttemptResult("TRANSIENT_OTHER", error="EOFError: result lost")
        return result


class RaisingRunner(LocalRunner):
    """Raises from the first `times` attempts of `op`, before the script runs."""

    def __init__(self, op: Operation, exception: Exception, times: int = 1) -> None:
        self.op = op
        self.exception = exception
        self.times = times
        self.current_op: Optional[Operation] = None

    def run(self, op: Operation, argv: List[str]) -> AttemptResult:
        self.current_op = op
        return super().run(op, argv)

    def run_raw(self, argv: List[str]) -> Tuple[int, str]:
        if self.current_op == self.op and self.times > 0:
            self.times -= 1
            raise self.exception
        return super().run_raw(argv)


class RecordingRunner(LockRunner):
    def __init__(self) -> None:
        self.calls: List[Tuple[str, str]] = []

    def run(self, op: Operation, argv: List[str]) -> AttemptResult:
        # argv is sh -c SCRIPT sh PATH TOKEN ...
        self.calls.append((op.value, argv[4]))
        return AttemptResult("ACQUIRED" if op == Operation.ACQUIRE else "RELEASED")


class StubRunner(LockRunner):
    """Returns `result` for the first attempt of `op`, and success for every other attempt."""

    def __init__(self, op: Operation, result: str) -> None:
        self.op = op
        self.result = result
        self.attempts = {Operation.ACQUIRE: 0, Operation.RELEASE: 0}

    def run(self, op: Operation, argv: List[str]) -> AttemptResult:
        self.attempts[op] += 1
        if op == self.op and self.attempts[op] == 1:
            return AttemptResult(self.result)
        return AttemptResult("ACQUIRED" if op == Operation.ACQUIRE else "RELEASED")


TRANSIENT_RESULTS = [
    "TRANSIENT_CONNECT",
    "TRANSIENT_TIMEOUT",
    "TRANSIENT_OUTPUT",
    "TRANSIENT_OTHER",
]


def lock_cfg(path: str, **kwargs) -> Dict[str, Any]:
    retval = dict(
        type="local",
        path=path,
        acquire_wait_time=1,
        acquire_timeout=10,
        release_wait_time=1,
        release_timeout=10,
    )
    retval.update(kwargs)
    return retval


class JobLocksTest(unittest.TestCase):

    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="syncdirector-locks-test-")
        self.addCleanup(shutil.rmtree, self.tmp_dir, ignore_errors=True)
        # A job id per test keeps each test's metrics apart.
        self.job_id = f"job-{uuid.uuid4().hex[:8]}"
        self.token = str(uuid.uuid4())
        self.shutdown = threading.Event()
        self.logger = structlog.get_logger("locks-test")

    def path(self, name: str) -> str:
        return os.path.join(self.tmp_dir, name)

    def job_locks(self, locks: List[Dict[str, Any]], runner: LockRunner, hosts=None) -> JobLocks:
        c = config.validate_config(
            dict(
                instance_id=INSTANCE_ID,
                local_host=LOCAL_HOST,
                cron_schedule="0 2 * * *",
                hosts=hosts or {},
                jobs=[
                    dict(
                        id=self.job_id,
                        locks=locks,
                        actions=[dict(id="a1", local_command="true")],
                    )
                ],
            ),
        )
        return JobLocks(
            logger=self.logger,
            config=c,
            job=c.jobs[0],
            token=self.token,
            mode="run",
            shutdown=self.shutdown,
            runner_for=lambda lock: runner,
        )

    def metric(self, name: str, path: str, **labels) -> float:
        value = REGISTRY.get_sample_value(
            name,
            dict(
                instance_id=INSTANCE_ID,
                job_id=self.job_id,
                lock_host=LOCAL_HOST,
                lock_path=path,
                **labels,
            ),
        )
        return 0 if value is None else value

    def attempts(self, path: str, op: Operation, result: str) -> float:
        return self.metric("syncdirector_lock_attempts_total", path, op=op.value, result=result)

    def hold(self, path: str, token: str = "T2", text: str = C2) -> None:
        result = LocalRunner().run(Operation.ACQUIRE, acquire_argv(path, token, text))
        self.assertEqual("ACQUIRED", result.result)

    def read(self, path: str) -> str:
        with open(path) as fh:
            return fh.read()

    def hold_mutex(self, path: str, seconds: float) -> subprocess.Popen:
        holder = subprocess.Popen(["flock", f"{path}.mutex", "sleep", str(seconds)])
        self.addCleanup(holder.wait)
        while subprocess.run(["flock", "-n", f"{path}.mutex", "true"]).returncode == 0:
            time.sleep(0.02)
        return holder

    # Cases --------------------------------------------------------------------

    def test_acquire_and_release(self):
        a, b = self.path("a"), self.path("b")
        locks = self.job_locks([lock_cfg(b), lock_cfg(a)], LocalRunner())
        self.assertIsNone(locks.acquire_all())
        for p in (a, b):
            self.assertIn(f"token={self.token}\n", self.read(p))
            self.assertIn(f"instance_id={INSTANCE_ID}\n", self.read(p))
            self.assertIn(f"job_id={self.job_id}\n", self.read(p))
            self.assertIn("mode=run", self.read(p))
        self.assertEqual([locks.states[0], locks.states[1]], locks.unfinished())
        self.assertFalse(locks.release_all())
        self.assertFalse(os.path.exists(a))
        self.assertFalse(os.path.exists(b))
        self.assertEqual([], locks.unfinished())
        self.assertEqual(1, self.attempts(a, Operation.ACQUIRE, "ACQUIRED"))
        self.assertEqual(1, self.attempts(a, Operation.RELEASE, "RELEASED"))

    def test_unfinished_right_after_an_attempt(self):
        # The attempt's metric is recorded right after in_progress is cleared, so unfinished() at
        # that point is what the shutdown cap would see between the attempt and its caller.
        a = self.path("a")
        locks = self.job_locks([lock_cfg(a)], LocalRunner())
        seen = []
        labels = metrics.LOCK_ATTEMPTS.labels

        def record(*args, **kwargs):
            seen.append(locks.unfinished())
            return labels(*args, **kwargs)

        with mock.patch.object(metrics.LOCK_ATTEMPTS, "labels", side_effect=record):
            self.assertIsNone(locks.acquire_all())
            self.assertFalse(locks.release_all())
        self.assertEqual([[locks.states[0]], []], seen)

    def test_mutual_exclusion_under_contention(self):
        lock_path = self.path("contended")
        log_path = self.path("intervals")
        # Each process records its time in the lock with O_APPEND writes, which do not interleave.
        child = f"""
import os, sys, time
sys.path.insert(0, {os.getcwd()!r})
from syncdirector.lib.lock_runner import LocalRunner, Operation
from syncdirector.lib.lock_scripts import acquire_argv, release_argv
runner = LocalRunner()
token = sys.argv[1]
fd = os.open({log_path!r}, os.O_WRONLY | os.O_APPEND | os.O_CREAT)
contents = "syncdirector-lock 1\\ntoken=" + token
for _ in range(10):
    while runner.run(Operation.ACQUIRE, acquire_argv({lock_path!r}, token, contents)).result != "ACQUIRED":
        time.sleep(0.005)
    enter = time.monotonic()
    time.sleep(0.01)
    leave = time.monotonic()
    os.write(fd, f"{{enter}} {{leave}}\\n".encode())
    # Another process's acquire may hold the mutex.
    while (result := runner.run(Operation.RELEASE, release_argv({lock_path!r}, token)).result) == "BUSY":
        time.sleep(0.005)
    assert result == "RELEASED", result
"""
        procs = [
            subprocess.Popen([sys.executable, "-c", child, f"T{i}"]) for i in range(4)
        ]
        for p in procs:
            self.addCleanup(p.kill)
        for p in procs:
            self.assertEqual(0, p.wait(timeout=120))
        intervals = sorted(
            tuple(map(float, line.split())) for line in self.read(log_path).splitlines()
        )
        self.assertEqual(40, len(intervals))
        for (_, leave), (enter, _) in zip(intervals, intervals[1:]):
            self.assertLessEqual(leave, enter)

    def test_held_lock_times_out(self):
        a, b = self.path("a"), self.path("b")
        self.hold(b)
        before = self.read(b)
        locks = self.job_locks([lock_cfg(a), lock_cfg(b, acquire_timeout=2)], LocalRunner())
        start = time.monotonic()
        with capture_logs() as logs:
            self.assertEqual(JobOutcome.LOCK_TIMEOUT, locks.acquire_all())
        elapsed = time.monotonic() - start
        # acquire_timeout plus one attempt.
        self.assertLess(elapsed, 2 + 1)
        self.assertGreaterEqual(self.attempts(b, Operation.ACQUIRE, "HELD"), 2)
        self.assertEqual(1, self.metric("syncdirector_lock_waits_timed_out_total", b))
        errors = [e for e in logs if e["log_level"] == "error"]
        self.assertEqual(1, len(errors))
        self.assertEqual(C2, errors[0]["holder"])
        self.assertEqual(self.token, errors[0]["token"])
        self.assertEqual(b, errors[0]["lock_path"])

        self.assertFalse(locks.release_all())
        self.assertFalse(os.path.exists(a))
        self.assertEqual(before, self.read(b))
        self.assertEqual(0, self.attempts(b, Operation.RELEASE, "NOTOURS"))

    def test_busy_mutex_clears(self):
        a = self.path("a")
        LocalRunner().run(Operation.RELEASE, release_argv(a, "T0"))  # Creates the mutex file.
        self.hold_mutex(a, 1.5)
        locks = self.job_locks([lock_cfg(a)], LocalRunner())
        with capture_logs() as logs:
            self.assertIsNone(locks.acquire_all())
        self.assertGreaterEqual(self.attempts(a, Operation.ACQUIRE, "BUSY"), 1)
        busy = [e for e in logs if e.get("event") == "lock mutex busy"]
        self.assertIn("fuser", busy[0]["hint"])
        self.assertFalse(locks.release_all())

    def test_lost_acquire_result_at_the_end_of_the_wait(self):
        a = self.path("a")
        locks = self.job_locks(
            [lock_cfg(a, acquire_timeout=2)], LostResultRunner((Operation.ACQUIRE,))
        )
        with capture_logs() as logs:
            self.assertEqual(JobOutcome.LOCK_TIMEOUT, locks.acquire_all())
        self.assertIn(f"token={self.token}\n", self.read(a))
        error = [e for e in logs if e["log_level"] == "error"][0]
        self.assertEqual(
            (a, self.token, "TRANSIENT_OTHER"),
            (error["lock_path"], error["token"], error["last_result"]),
        )
        self.assertFalse(locks.release_all())
        self.assertIn(f"token={self.token}\n", self.read(a))
        self.assertEqual(0, self.attempts(a, Operation.RELEASE, "RELEASED"))

    def test_error_write_after_mv(self):
        a = self.path("a")
        shim_dir = self.path("bin")
        os.mkdir(shim_dir)
        real_sync = shutil.which("sync")
        # Fails the sync of the lock file and its directory, after the mv.
        with open(os.path.join(shim_dir, "sync"), "w") as fh:
            fh.write(f'#!/bin/sh\n[ "$#" -ge 2 ] && exit 1\nexec {real_sync} "$@"\n')
        os.chmod(os.path.join(shim_dir, "sync"), 0o755)
        locks = self.job_locks([lock_cfg(a)], LocalRunner())
        with mock.patch.dict(os.environ, {"PATH": f"{shim_dir}:{os.environ['PATH']}"}):
            self.assertEqual(JobOutcome.ACQUIRE_ERROR, locks.acquire_all())
        self.assertEqual(1, self.attempts(a, Operation.ACQUIRE, "ERROR_WRITE"))
        self.assertIn(f"token={self.token}\n", self.read(a))
        self.assertFalse(locks.release_all())
        self.assertIn(f"token={self.token}\n", self.read(a))

    def test_shutdown_before_a_lock_attempt(self):
        a = self.path("a")
        self.shutdown.set()
        locks = self.job_locks([lock_cfg(a)], LocalRunner())
        self.assertEqual(JobOutcome.SHUTDOWN, locks.acquire_all())
        self.assertFalse(os.path.exists(a))
        self.assertEqual(0, self.attempts(a, Operation.ACQUIRE, "ACQUIRED"))
        self.assertEqual(0, self.metric("syncdirector_lock_wait_seconds_count", a))

    def test_shutdown_during_a_lock_wait(self):
        a, b = self.path("a"), self.path("b")
        self.hold(b)
        before = self.read(b)
        locks = self.job_locks(
            [lock_cfg(a), lock_cfg(b, acquire_wait_time=30, acquire_timeout=60)], LocalRunner()
        )
        timer = threading.Timer(0.5, self.shutdown.set)
        timer.start()
        start = time.monotonic()
        self.assertEqual(JobOutcome.SHUTDOWN, locks.acquire_all())
        self.assertLess(time.monotonic() - start, 2)
        self.assertEqual(1, self.metric("syncdirector_lock_wait_seconds_count", a))
        self.assertEqual(1, self.metric("syncdirector_lock_wait_seconds_count", b))
        self.assertFalse(locks.release_all())
        self.assertFalse(os.path.exists(a))
        self.assertEqual(before, self.read(b))

    def test_exception_in_release_is_retried(self):
        a, b = self.path("a"), self.path("b")
        runner = RaisingRunner(Operation.RELEASE, EOFError("injected"))
        locks = self.job_locks([lock_cfg(a), lock_cfg(b)], runner)
        self.assertIsNone(locks.acquire_all())
        self.assertFalse(locks.release_all())
        self.assertFalse(os.path.exists(a))
        self.assertFalse(os.path.exists(b))
        # Released in reverse order, so b's first attempt raised.
        self.assertEqual(1, self.attempts(b, Operation.RELEASE, "TRANSIENT_OTHER"))
        self.assertEqual(1, self.attempts(b, Operation.RELEASE, "RELEASED"))

    def test_lost_release_result(self):
        a = self.path("a")
        locks = self.job_locks([lock_cfg(a)], LostResultRunner((Operation.RELEASE,), times=1))
        self.assertIsNone(locks.acquire_all())
        self.assertFalse(locks.release_all())
        self.assertEqual(1, self.attempts(a, Operation.RELEASE, "TRANSIENT_OTHER"))
        self.assertEqual(1, self.attempts(a, Operation.RELEASE, "ABSENT"))
        self.assertFalse(os.path.exists(a))

    def test_release_busy_clears(self):
        a = self.path("a")
        locks = self.job_locks([lock_cfg(a)], LocalRunner())
        self.assertIsNone(locks.acquire_all())
        self.hold_mutex(a, 1.5)
        self.assertFalse(locks.release_all())
        self.assertGreaterEqual(self.attempts(a, Operation.RELEASE, "BUSY"), 1)
        self.assertFalse(os.path.exists(a))

    def test_release_perm_gives_up_at_once(self):
        if os.geteuid() == 0:
            self.skipTest("root can write a mode 0444 file")
        a = self.path("a")
        locks = self.job_locks([lock_cfg(a)], LocalRunner())
        self.assertIsNone(locks.acquire_all())
        os.chmod(f"{a}.mutex", 0o444)
        self.assertTrue(locks.release_all())
        self.assertEqual(1, self.attempts(a, Operation.RELEASE, "ERROR_PERM"))
        self.assertEqual(1, self.metric("syncdirector_releases_given_up_total", a, reason="PERM"))
        self.assertIn(f"token={self.token}\n", self.read(a))

    def test_release_timeout(self):
        a = self.path("a")
        locks = self.job_locks(
            [lock_cfg(a, release_timeout=1)], LostResultRunner((Operation.RELEASE,))
        )
        self.assertIsNone(locks.acquire_all())
        with capture_logs() as logs:
            self.assertTrue(locks.release_all())
        self.assertEqual(
            1, self.metric("syncdirector_releases_given_up_total", a, reason="TIMEOUT")
        )
        gave_up = [e for e in logs if e["log_level"] == "error"][0]
        self.assertEqual(self.token, gave_up["token"])
        self.assertEqual("TIMEOUT", gave_up["reason"])

    @mock.patch("syncdirector.lib.locks.jittered", return_value=0)
    def test_acquire_result_classes(self, _):
        # Written out rather than taken from the code's own sets, so that a change to which
        # results are retried fails here.
        fails = [
            f"ERROR_{reason}"
            for reason in (
                "NOPARENT",
                "PERM",
                "MUTEXNOTFILE",
                "NOTFILE",
                "TMPNOTFILE",
                "FOREIGN",
                "VERSION",
                "READ",
                "WRITE",
            )
        ] + ["HOSTKEY", "AUTH"]
        retried = ["HELD", "BUSY", "ERROR_MUTEX"] + TRANSIENT_RESULTS
        cases = [(r, JobOutcome.ACQUIRE_ERROR, 1) for r in fails]
        cases += [(r, None, 2) for r in retried]
        for result, outcome, attempts in cases:
            with self.subTest(msg=result):
                runner = StubRunner(Operation.ACQUIRE, result)
                locks = self.job_locks([lock_cfg(self.path("a"))], runner)
                self.assertEqual(outcome, locks.acquire_all())
                self.assertEqual(attempts, runner.attempts[Operation.ACQUIRE])

    @mock.patch("syncdirector.lib.locks.jittered", return_value=0)
    def test_release_result_classes(self, _):
        # Written out rather than taken from the code's own sets, so that a change to which
        # results are retried fails here.
        gives_up = ["ERROR_PERM", "ERROR_NOTFILE", "ERROR_MUTEXNOTFILE", "HOSTKEY"]
        retried = ["ERROR_READ", "ERROR_RM", "ERROR_MUTEX", "BUSY", "AUTH"] + TRANSIENT_RESULTS
        cases = [(r, True, 1) for r in gives_up] + [(r, False, 2) for r in retried]
        for result, gave_up, attempts in cases:
            with self.subTest(msg=result):
                runner = StubRunner(Operation.RELEASE, result)
                locks = self.job_locks([lock_cfg(self.path("a"))], runner)
                self.assertIsNone(locks.acquire_all())
                self.assertEqual(gave_up, locks.release_all())
                self.assertEqual(attempts, runner.attempts[Operation.RELEASE])

    def test_lock_order(self):
        runner = RecordingRunner()
        hosts = {
            name: dict(user="root", address=f"{name}.example.com", private_ssh_key="/k")
            for name in ("a", "z")
        }
        locks = self.job_locks(
            [
                dict(lock_cfg("/l"), type="remote", host="z"),
                lock_cfg("/l"),
                dict(lock_cfg("/l"), type="remote", host="a"),
                lock_cfg("/k"),
            ],
            runner,
            hosts=hosts,
        )
        self.assertEqual(
            ["a.example.com", LOCAL_HOST, LOCAL_HOST, "z.example.com"],
            [s.lock_host for s in locks.states],
        )
        self.assertEqual(["/l", "/k", "/l", "/l"], [s.path for s in locks.states])
        self.assertIsNone(locks.acquire_all())
        self.assertEqual(
            [("acquire", "/l"), ("acquire", "/k"), ("acquire", "/l"), ("acquire", "/l")],
            runner.calls,
        )
