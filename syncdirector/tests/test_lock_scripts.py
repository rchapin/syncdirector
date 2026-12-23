# This software is released under the Revised BSD License.
# See LICENSE for details
#
# Copyright (c) 2019, Ryan Chapin, https//:www.ryanchapin.com
# All rights reserved.

import subprocess
import unittest
from typing import List, Tuple

from syncdirector.lib.lock_scripts import LockFileContents
from syncdirector.tests.lock_script_cases import LockScriptCases

TIMEOUT_SECONDS = 10


class LocalLockScriptTest(LockScriptCases, unittest.TestCase):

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
