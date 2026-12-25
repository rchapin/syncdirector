# This software is released under the Revised BSD License.
# See LICENSE for details
#
# Copyright (c) 2019-2026, Ryan Chapin, https://www.ryanchapin.com
# All rights reserved.

from typing import List, Tuple

from syncdirector.integration_tests.int_test_utils import ContainerType
from syncdirector.integration_tests.it_base import RemoteLockITBase
from syncdirector.tests.lock_script_cases import LockScriptCases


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
