# This software is released under the Revised BSD License.
# See LICENSE for details
#
# Copyright (c) 2019, Ryan Chapin, https//:www.ryanchapin.com
# All rights reserved.

import shlex
import time
from abc import abstractmethod
from typing import List, Tuple

from syncdirector.lib.lock_scripts import LockFileContents, acquire_argv, release_argv


def contents(token: str, instance_id: str) -> str:
    return LockFileContents(
        token=token,
        instance_id=instance_id,
        job_id="job1",
        hostname="inst.example.com",
        pid=1234,
        acquired_at="2026-12-20T14:03:07-05:00",
        mode="run",
    ).render()


C1 = contents("T1", "a")
C2 = contents("T2", "b")

HOLD_MUTEX_SECONDS = 5


class LockScriptCases:
    """
    The lock script cases, run on a lock host through `shell` and `run_script`. Every file on the
    lock host is set up and checked with shell commands, so that the same cases run on the local
    host and in a container.
    """

    @abstractmethod
    def shell(self, cmd: str) -> Tuple[int, str]:
        """Runs cmd with sh on the lock host, returning its exit code and stdout."""

    @abstractmethod
    def run_script(self, argv: List[str]) -> str:
        """Runs a lock script as syncdirector does, returning its stdout."""

    # Set by the TestCase that mixes this in.
    assertEqual: object
    assertTrue: object
    assertFalse: object
    assertIn: object
    skipTest: object
    addCleanup: object

    def setUp(self):
        rc, out = self.shell("mktemp -d")
        self.assertEqual(0, rc)
        self.work_dir = out.strip()
        self.addCleanup(self.shell, f"chmod -R u+rwx {q(self.work_dir)}; rm -rf {q(self.work_dir)}")
        self.shell(f"mkdir {q(self.work_dir)}/locks")
        self.lock = f"{self.work_dir}/locks/l1"
        self.mutex = f"{self.lock}.mutex"

    # Helpers ------------------------------------------------------------------

    def acquire(self, token: str, lock_contents: str) -> Tuple[str, str]:
        """Returns the status line and the whole output."""
        out = self.run_script(acquire_argv(self.lock, token, lock_contents))
        return last_line(out), out

    def release(self, token: str) -> str:
        return last_line(self.run_script(release_argv(self.lock, token)))

    def exists(self, path: str) -> bool:
        return self.shell(f"[ -e {q(path)} ]")[0] == 0

    def read(self, path: str) -> str:
        rc, out = self.shell(f"cat {q(path)}")
        self.assertEqual(0, rc, f"cannot read {path}")
        return out

    def write(self, path: str, text: str) -> None:
        self.assertEqual(0, self.shell(f"printf '%s\\n' {q(text)} > {q(path)}")[0])

    def is_root(self) -> bool:
        return self.shell("id -u")[1].strip() == "0"

    def hold_mutex(self) -> None:
        """Holds the flock on the mutex file from another process, for HOLD_MUTEX_SECONDS."""
        self.shell(f"(flock {q(self.mutex)} sleep {HOLD_MUTEX_SECONDS} >/dev/null 2>&1 &)")
        deadline = time.monotonic() + HOLD_MUTEX_SECONDS
        while self.shell(f"flock -n {q(self.mutex)} true")[0] == 0:
            self.assertTrue(time.monotonic() < deadline, "mutex was not taken by the holder")
            time.sleep(0.05)

    # Cases --------------------------------------------------------------------

    def test_first_use(self):
        self.assertFalse(self.exists(self.mutex))
        self.assertEqual("ACQUIRED", self.acquire("T1", C1)[0])
        self.assertEqual(C1 + "\n", self.read(self.lock))
        self.assertTrue(self.exists(self.mutex))
        self.assertFalse(self.exists(f"{self.lock}.tmp"))

    def test_held(self):
        self.acquire("T2", C2)
        status, out = self.acquire("T1", C1)
        self.assertEqual("HELD", status)
        self.assertEqual(C2 + "\nHELD\n", out)
        self.assertEqual(C2 + "\n", self.read(self.lock))

    def test_lost_acquire_result(self):
        self.acquire("T1", C1)
        self.assertEqual("ACQUIRED", self.acquire("T1", C1)[0])
        self.assertEqual(C1 + "\n", self.read(self.lock))

    def test_release_not_ours(self):
        self.acquire("T2", C2)
        self.assertEqual("NOTOURS", self.release("T1"))
        self.assertEqual(C2 + "\n", self.read(self.lock))

    def test_busy_mutex(self):
        self.acquire("T1", C1)
        self.hold_mutex()
        self.assertEqual("BUSY", self.acquire("T2", C2)[0])
        self.assertEqual("BUSY", self.release("T1"))
        self.assertEqual(C1 + "\n", self.read(self.lock))

    def test_mutex_not_writable(self):
        if self.is_root():
            self.skipTest("root can write a mode 0444 file")
        self.acquire("T1", C1)
        self.shell(f"chmod 444 {q(self.mutex)}")
        self.assertEqual("ERROR PERM", self.acquire("T2", C2)[0])
        self.assertEqual("ERROR PERM", self.release("T1"))
        self.assertEqual(C1 + "\n", self.read(self.lock))

    def test_mutex_not_a_regular_file(self):
        self.write(self.lock, C1)
        self.shell(f"mkdir {q(self.mutex)}")
        self.assertEqual("ERROR MUTEXNOTFILE", self.acquire("T2", C2)[0])
        self.assertEqual("ERROR MUTEXNOTFILE", self.release("T1"))
        self.assertEqual(C1 + "\n", self.read(self.lock))

    def test_release_ours(self):
        self.acquire("T1", C1)
        self.assertEqual("RELEASED", self.release("T1"))
        self.assertFalse(self.exists(self.lock))
        self.assertTrue(self.exists(self.mutex))

    def test_release_absent(self):
        self.assertEqual("ABSENT", self.release("T1"))

    def test_foreign(self):
        self.write(self.lock, "not a lock")
        self.assertEqual("ERROR FOREIGN", self.acquire("T1", C1)[0])
        self.assertEqual("not a lock\n", self.read(self.lock))

    def test_newer_version(self):
        self.write(self.lock, "syncdirector-lock 2\ntoken=T9")
        self.assertEqual("ERROR VERSION", self.acquire("T1", C1)[0])
        self.assertEqual("syncdirector-lock 2\ntoken=T9\n", self.read(self.lock))

    def test_not_a_regular_file(self):
        self.shell(f"mkdir {q(self.lock)}")
        self.assertEqual("ERROR NOTFILE", self.acquire("T1", C1)[0])
        self.assertEqual("ERROR NOTFILE", self.release("T1"))

    def test_temp_not_a_regular_file(self):
        self.shell(f"mkdir {q(self.lock)}.tmp")
        self.assertEqual("ERROR TMPNOTFILE", self.acquire("T1", C1)[0])
        self.assertFalse(self.exists(self.lock))

    def test_missing_parent(self):
        self.lock = f"{self.work_dir}/missing/l1"
        self.mutex = f"{self.lock}.mutex"
        self.assertEqual("ERROR NOPARENT", self.acquire("T1", C1)[0])
        self.assertFalse(self.exists(f"{self.work_dir}/missing"))

    def test_lock_file_not_readable(self):
        if self.is_root():
            self.skipTest("root can read a mode 0000 file")
        self.acquire("T1", C1)
        self.shell(f"chmod 000 {q(self.lock)}")
        self.assertEqual("ERROR READ", self.acquire("T2", C2)[0])
        self.assertEqual("ERROR READ", self.release("T1"))
        self.shell(f"chmod 644 {q(self.lock)}")
        self.assertEqual(C1 + "\n", self.read(self.lock))

    def test_lock_dir_not_writable(self):
        if self.is_root():
            self.skipTest("root can write in a mode 0555 directory")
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

    def test_values_are_not_interpolated(self):
        # A token or contents holding shell syntax is written as given.
        token = "T1'; touch \"$LOCK.pwned\"; echo '"
        text = contents(token, "$(touch pwned)")
        self.assertEqual("ACQUIRED", self.acquire(token, text)[0])
        self.assertEqual(text + "\n", self.read(self.lock))
        self.assertFalse(self.exists(f"{self.lock}.pwned"))
        self.assertEqual("RELEASED", self.release(token))


def q(s: str) -> str:
    return shlex.quote(s)


def last_line(out: str) -> str:
    lines = out.strip().splitlines()
    return lines[-1] if lines else ""
