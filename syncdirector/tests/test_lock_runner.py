# This software is released under the Revised BSD License.
# See LICENSE for details
#
# Copyright (c) 2019, Ryan Chapin, https//:www.ryanchapin.com
# All rights reserved.

import os
import shutil
import tempfile
import unittest

import paramiko

from syncdirector.lib.config import HostConfig
from syncdirector.lib.lock_runner import HOSTKEY, Operation, RemoteRunner
from syncdirector.lib.lock_scripts import release_argv


class RemoteRunnerTest(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="syncdirector-lock-runner-test-")
        self.addCleanup(shutil.rmtree, self.tmp_dir, ignore_errors=True)

    def test_malformed_known_hosts_line(self):
        # known_hosts is loaded before the connection is opened, so no host is contacted.
        known_hosts = os.path.join(self.tmp_dir, "known_hosts")
        with open(known_hosts, "w") as fh:
            fh.write("other.example.com ssh-ed25519 AAAA!!notbase64\n")
        host = HostConfig(user="root", address="lock.invalid", private_ssh_key="/unused")
        runner = RemoteRunner(host, paramiko.RSAKey.generate(1024), known_hosts)
        result = runner.run(Operation.RELEASE, release_argv("/locks/a", "T1"))
        self.assertEqual(HOSTKEY, result.result)
        self.assertIn("InvalidHostKey", result.error)
