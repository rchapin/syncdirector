# This software is released under the Revised BSD License.
# See LICENSE for details
#
# Copyright (c) 2019-2026, Ryan Chapin, https://www.ryanchapin.com
# All rights reserved.

import os
import shutil
import tempfile
import time
import unittest
import uuid
from typing import Any, Dict, List, Optional

from syncdirector.lib.lock_scripts import LockFileContents
from syncdirector.tests.instance_process import free_port, wait_timeout

KILL_GRACE = 2
LOCAL_HOST = "inst.example.com"
# Long enough for a start-up, a job, and a shutdown.
PROCESS_TIMEOUT = wait_timeout(30)


def wait_for(condition, timeout: float = 10) -> bool:
    deadline = time.monotonic() + wait_timeout(timeout)
    while not condition():
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)
    return True


class SyncDirectorTestBase(unittest.TestCase):

    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="syncdirector-test-")
        self.addCleanup(shutil.rmtree, self.tmp_dir, ignore_errors=True)
        self.instance_id = f"test-{uuid.uuid4().hex[:8]}"
        self.pid_dir = os.path.join(self.tmp_dir, "pid")
        os.makedirs(self.pid_dir)
        self.pid_file = os.path.join(self.pid_dir, f"syncdirector-{self.instance_id}.pid")

    def path(self, name: str) -> str:
        return os.path.join(self.tmp_dir, name)

    def lock(self, name: str = "l1", **kwargs) -> Dict[str, Any]:
        retval: Dict[str, Any] = dict(
            type="local",
            path=self.path(name),
            acquire_wait_time=1,
            acquire_timeout=10,
            release_wait_time=1,
            release_timeout=10,
        )
        retval.update(kwargs)
        return retval

    def job(self, job_id: str, commands: List[str], locks: Optional[List] = None) -> Dict[str, Any]:
        return dict(
            id=job_id,
            locks=[self.lock()] if locks is None else locks,
            actions=[dict(id=f"a{i}", local_command=c) for i, c in enumerate(commands, 1)],
        )

    def app_config(self, jobs: List[Dict[str, Any]], **kwargs) -> Dict[str, Any]:
        retval: Dict[str, Any] = dict(
            instance_id=self.instance_id,
            local_host=LOCAL_HOST,
            cron_schedule="0 0 1 1 *",
            pid_file_dir=self.pid_dir,
            kill_grace=KILL_GRACE,
            metrics=dict(addr="127.0.0.1", port=free_port(), linger=0),
            jobs=jobs,
        )
        retval.update(kwargs)
        return retval

    def lock_file(self, name: str = "l1") -> str:
        try:
            with open(self.path(name)) as fh:
                return fh.read()
        except FileNotFoundError:
            return ""

    def hold_lock(self, name: str) -> str:
        """Writes a lock file held by another run, and returns its contents."""
        held = (
            LockFileContents(
                token="other",
                instance_id="other",
                job_id="j1",
                hostname="other",
                pid=1,
                acquired_at="2026-01-01T00:00:00+00:00",
                mode="run",
            ).render()
            # As acquire writes it, so that HELD is on a line of its own.
            + "\n"
        )
        with open(self.path(name), "w") as fh:
            fh.write(held)
        return held
