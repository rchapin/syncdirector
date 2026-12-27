# This software is released under the Revised BSD License.
# See LICENSE for details
#
# Copyright (c) 2019-2026, Ryan Chapin, https://www.ryanchapin.com
# All rights reserved.

import os
import shutil
import tempfile
import threading
import unittest
import uuid
from typing import Any, Dict, List, Optional, Tuple
from unittest import mock

import structlog
from prometheus_client import REGISTRY
from structlog.testing import capture_logs

from syncdirector.lib import config
from syncdirector.lib.enums import JobOutcome
from syncdirector.lib.lock_runner import AttemptResult, LocalRunner, LockRunner, Operation
from syncdirector.lib.locks import JobLocks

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
                        actions=[dict(id="a1", command="true")],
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
        return self.metric(
            "syncdirector_lock_attempts_total", path, operation=op.value, result=result
        )

    def read(self, path: str) -> str:
        with open(path) as fh:
            return fh.read()

    # Cases --------------------------------------------------------------------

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

    def test_lost_release_result(self):
        a = self.path("a")
        locks = self.job_locks([lock_cfg(a)], LostResultRunner((Operation.RELEASE,), times=1))
        self.assertIsNone(locks.acquire_all())
        self.assertFalse(locks.release_all())
        self.assertEqual(1, self.attempts(a, Operation.RELEASE, "TRANSIENT_OTHER"))
        self.assertEqual(1, self.attempts(a, Operation.RELEASE, "ABSENT"))
        self.assertFalse(os.path.exists(a))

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
