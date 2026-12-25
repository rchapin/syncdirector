# This software is released under the Revised BSD License.
# See LICENSE for details
#
# Copyright (c) 2019-2026, Ryan Chapin, https://www.ryanchapin.com
# All rights reserved.

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from typing import List, Tuple

from syncdirector.lib.lock_scripts import LockFileContents
from syncdirector.tests.instance_process import wait_timeout
from syncdirector.tests.lock_script_cases import C1, C2, LockScriptCases, q

TIMEOUT_SECONDS = wait_timeout(10)


class LocalLockScriptTest(LockScriptCases, unittest.TestCase):
    """The lock script cases on the test host, in a temp directory, with no containers."""

    def shell(self, cmd: str) -> Tuple[int, str]:
        result = subprocess.run(
            ["sh", "-c", cmd], capture_output=True, text=True, timeout=TIMEOUT_SECONDS
        )
        return result.returncode, result.stdout

    def run_script(self, argv: List[str]) -> str:
        result = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=TIMEOUT_SECONDS,
            start_new_session=True,
        )
        self.assertEqual(0, result.returncode, f"stderr={result.stderr}")
        return result.stdout

    # Cases that take a permission away, so they run only here: root ignores file permissions, and
    # the containers' lock host user is root.

    def test_mutex_not_writable(self):
        self.acquire("T1", C1)
        self.shell(f"chmod 444 {q(self.mutex)}")
        self.assertEqual("ERROR PERM", self.acquire("T2", C2)[0])
        self.assertEqual("ERROR PERM", self.release("T1"))
        self.assertEqual(C1 + "\n", self.read(self.lock))

    def test_lock_file_not_readable(self):
        self.acquire("T1", C1)
        self.shell(f"chmod 000 {q(self.lock)}")
        self.assertEqual("ERROR READ", self.acquire("T2", C2)[0])
        self.assertEqual("ERROR READ", self.release("T1"))
        self.shell(f"chmod 644 {q(self.lock)}")
        self.assertEqual(C1 + "\n", self.read(self.lock))

    def test_lock_dir_not_writable(self):
        # The mutex file is left from an earlier run and is writable, so that only the temp file
        # and the lock file fail.
        self.acquire("T1", C1)
        self.release("T1")
        self.shell(f"chmod 555 {q(self.work_dir)}/locks")
        self.assertEqual("ERROR WRITE", self.acquire("T1", C1)[0])
        self.assertFalse(self.exists(self.lock))
        self.shell(f"chmod 755 {q(self.work_dir)}/locks")
        self.acquire("T1", C1)
        self.shell(f"chmod 555 {q(self.work_dir)}/locks")
        self.assertEqual("ERROR RM", self.release("T1"))
        self.assertEqual(C1 + "\n", self.read(self.lock))


class LockFileContentsTest(unittest.TestCase):

    def contents(self, **kwargs) -> LockFileContents:
        fields = dict(
            token="T1",
            instance_id="nightly-a",
            job_id="nightly",
            hostname="inst.example.com",
            pid=1234,
            acquired_at="2026-12-20T14:03:07-05:00",
            mode="run",
        )
        fields.update(kwargs)
        return LockFileContents(**fields)

    def test_render(self):
        self.assertEqual(
            "syncdirector-lock 1\n"
            "token=T1\n"
            "instance_id=nightly-a\n"
            "job_id=nightly\n"
            "hostname=inst.example.com\n"
            "pid=1234\n"
            "acquired_at=2026-12-20T14:03:07-05:00\n"
            "mode=run",
            self.contents().render(),
        )

    def test_line_breaks_rejected(self):
        for value in ("a\nb", "a\rb"):
            with self.subTest(msg=repr(value)):
                with self.assertRaises(ValueError) as cm:
                    self.contents(hostname=value).render()
                self.assertIn("hostname", str(cm.exception))


class MutualExclusionTest(unittest.TestCase):

    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="syncdirector-mutex-test-")
        self.addCleanup(shutil.rmtree, self.tmp_dir, ignore_errors=True)

    def read_lines(self, path: str) -> List[str]:
        with open(path) as fh:
            return fh.read().splitlines()

    def test_mutual_exclusion_under_contention(self):
        lock_path = os.path.join(self.tmp_dir, "contended")
        log_path = os.path.join(self.tmp_dir, "intervals")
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
            self.assertEqual(0, p.wait(timeout=wait_timeout(120)))
        intervals = sorted(
            tuple(map(float, line.split())) for line in self.read_lines(log_path)
        )
        self.assertEqual(40, len(intervals))
        for (_, leave), (enter, _) in zip(intervals, intervals[1:]):
            self.assertLessEqual(leave, enter)
