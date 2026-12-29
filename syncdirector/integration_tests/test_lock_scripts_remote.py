# This software is released under the Revised BSD License.
# See LICENSE for details
#
# Copyright (c) 2019-2026, Ryan Chapin, https://www.ryanchapin.com
# All rights reserved.

import uuid
from typing import List, Tuple

from syncdirector.integration_tests.int_test_utils import ContainerType
from syncdirector.integration_tests.it_base import RemoteLockITBase
from syncdirector.lib.lock_scripts import acquire_argv, release_argv
from syncdirector.tests.lock_script_cases import C1, C2, LockScriptCases, contents, last_line, q

# Set up by the image's Dockerfile.
LOCK_DIR = "/var/lib/syncdirector-locks"
LOCK_GROUP = "locks"
LOCK_USERS = ("lockuser1", "lockuser2")


class RemoteLockScriptTest(LockScriptCases, RemoteLockITBase):
    """The lock script cases, run in a container, whose root login shell is busybox ash."""

    def setUp(self):
        # Called explicitly, in this order, because LockScriptCases.setUp makes its work directory
        # in the container, which RemoteLockITBase.setUp starts.
        RemoteLockITBase.setUp(self)
        self.runner = self.remote_runner(ContainerType.REMOTE)
        LockScriptCases.setUp(self)

    def shell(self, cmd: str) -> Tuple[int, str]:
        return self.container_shell(ContainerType.REMOTE, cmd)

    def run_script(self, argv: List[str]) -> str:
        # run_raw rather than run, so that a case checks the script's own output: parse_output has
        # its own tests. The argv crosses SSH as one string, which the container's login shell,
        # busybox ash, splits back into the same arguments.
        returncode, stdout = self.runner.run_raw(argv)
        self.assertEqual(0, returncode)
        return stdout


class SharedGroupLockScriptTest(RemoteLockITBase):
    """
    One lock path used by several users, who share it through the group of the image's setgid lock
    directory. The other cases run as root, which ignores file permissions.
    """

    def setUp(self):
        super().setUp()
        self.lock = f"{LOCK_DIR}/{uuid.uuid4().hex}"
        self.mutex = f"{self.lock}.mutex"
        self.tmp = f"{self.lock}.tmp"
        self.addCleanup(self.shell, f"rm -f {q(self.lock)} {q(self.mutex)} {q(self.tmp)}")
        self.runners = {
            user: self.remote_runner(ContainerType.REMOTE, user=user)
            for user in ("root",) + LOCK_USERS
        }
        # So that the files' modes come from the scripts and not from a permissive login umask.
        for user in LOCK_USERS:
            self.assertEqual(0o022, int(self.run_as(user, ["sh", "-c", "umask"]), 8), user)

    # Helpers ------------------------------------------------------------------

    def shell(self, cmd: str) -> Tuple[int, str]:
        return self.container_shell(ContainerType.REMOTE, cmd)

    def run_as(self, user: str, argv: List[str]) -> str:
        returncode, stdout = self.runners[user].run_raw(argv)
        self.assertEqual(0, returncode)
        return stdout

    def acquire(self, user: str, token: str, lock_contents: str) -> str:
        return last_line(self.run_as(user, acquire_argv(self.lock, token, lock_contents)))

    def release(self, user: str, token: str) -> str:
        return last_line(self.run_as(user, release_argv(self.lock, token)))

    def mode_and_group(self, path: str) -> str:
        rc, out = self.shell(f"stat -c '%a %G' {q(path)}")
        self.assertEqual(0, rc, f"cannot stat {path}")
        return out.strip()

    def read_lock(self) -> str:
        rc, out = self.shell(f"cat {q(self.lock)}")
        self.assertEqual(0, rc, f"cannot read {self.lock}")
        return out

    def assert_users_exclude_each_other(self) -> None:
        user1, user2 = LOCK_USERS
        self.assertEqual("ACQUIRED", self.acquire(user1, "T1", C1))
        self.assertEqual("HELD", self.acquire(user2, "T2", C2))
        self.assertEqual("RELEASED", self.release(user1, "T1"))
        self.assertEqual("ACQUIRED", self.acquire(user2, "T2", C2))
        self.assertEqual("RELEASED", self.release(user2, "T2"))

    # Cases --------------------------------------------------------------------

    def test_users_share_lock(self):
        self.assert_users_exclude_each_other()

    def test_users_share_lock_root_created(self):
        # A root instance taking the lock locally, before any remote instance.
        self.assertEqual("ACQUIRED", self.acquire("root", "T0", contents("T0", "root")))
        self.assertEqual("RELEASED", self.release("root", "T0"))
        self.assert_users_exclude_each_other()

    def test_files_group_owned_and_writable(self):
        self.assertEqual("ACQUIRED", self.acquire(LOCK_USERS[0], "T1", C1))
        self.assertEqual(f"664 {LOCK_GROUP}", self.mode_and_group(self.mutex))
        self.assertEqual(f"664 {LOCK_GROUP}", self.mode_and_group(self.lock))

    def test_temp_file_left_by_other_user(self):
        user1, user2 = LOCK_USERS
        self.assertEqual("ACQUIRED", self.acquire(user1, "T1", C1))
        self.assertEqual("RELEASED", self.release(user1, "T1"))
        # As an acquire by user1 that stopped before its rename leaves it: the mode is the one
        # test_files_group_owned_and_writable checks the scripts give their files.
        self.run_as(user1, ["sh", "-c", 'echo partial > "$1" && chmod 664 "$1"', "sh", self.tmp])
        self.assertEqual("ACQUIRED", self.acquire(user2, "T2", C2))
        self.assertEqual(C2 + "\n", self.read_lock())
