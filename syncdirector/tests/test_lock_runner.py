# This software is released under the Revised BSD License.
# See LICENSE for details
#
# Copyright (c) 2019-2026, Ryan Chapin, https://www.ryanchapin.com
# All rights reserved.

import os
import shutil
import socket
import tempfile
import unittest
from unittest import mock

import invoke
import paramiko
from paramiko.hostkeys import InvalidHostKey
from paramiko.ssh_exception import NoValidConnectionsError

from syncdirector.lib import lock_runner
from syncdirector.lib.config import HostConfig
from syncdirector.lib.lock_runner import (
    HOSTKEY,
    LocalRunner,
    Operation,
    RemoteRunner,
    UnknownHostKeyException,
    classify_exception,
    parse_output,
)
from syncdirector.lib.lock_scripts import release_argv

ACQUIRE, RELEASE = Operation.ACQUIRE, Operation.RELEASE
HOLDER = "syncdirector-lock 1\ntoken=T2"


class ParseOutputTest(unittest.TestCase):
    def test_parse_output(self):
        acquire_reasons = (
            "NOPARENT",
            "PERM",
            "MUTEX",
            "MUTEXNOTFILE",
            "NOTFILE",
            "TMPNOTFILE",
            "FOREIGN",
            "VERSION",
            "READ",
            "WRITE",
        )
        release_reasons = ("PERM", "MUTEX", "MUTEXNOTFILE", "NOTFILE", "RM", "READ")
        # (name, op, returncode, stdout, expected result, expected output)
        cases = [
            (f"{op.value} {status}", op, 0, f"{status}\n", status, "")
            for op, statuses in (
                (ACQUIRE, ("ACQUIRED", "HELD", "BUSY")),
                (RELEASE, ("RELEASED", "NOTOURS", "ABSENT", "BUSY")),
            )
            for status in statuses
        ]
        cases += [
            (f"{op.value} ERROR {reason}", op, 0, f"ERROR {reason}\n", f"ERROR_{reason}", "")
            for op, reasons in ((ACQUIRE, acquire_reasons), (RELEASE, release_reasons))
            for reason in reasons
        ]
        cases += [
            ("HELD with the holder", ACQUIRE, 0, f"{HOLDER}\nHELD\n", "HELD", HOLDER),
            ("status of the other op", ACQUIRE, 0, "RELEASED\n", "TRANSIENT_OUTPUT", None),
            ("reason of the other op", ACQUIRE, 0, "ERROR RM\n", "TRANSIENT_OUTPUT", None),
            ("unknown reason", RELEASE, 0, "ERROR NOPE\n", "TRANSIENT_OUTPUT", None),
            ("unparseable line", ACQUIRE, 0, "hello\n", "TRANSIENT_OUTPUT", None),
            ("no output", ACQUIRE, 0, "", "TRANSIENT_OUTPUT", None),
            ("non-zero exit", ACQUIRE, 1, "ACQUIRED\n", "TRANSIENT_OUTPUT", None),
            # A holder file edited so that it does not end with a newline runs into the status.
            ("holder with no final newline", ACQUIRE, 0, f"{HOLDER}HELD\n", "TRANSIENT_OUTPUT", None),
        ]
        for name, op, returncode, stdout, result, output in cases:
            with self.subTest(msg=name):
                actual = parse_output(op, returncode, stdout)
                self.assertEqual(result, actual.result)
                if output is not None:
                    self.assertEqual(output, actual.output)
                    self.assertIsNone(actual.error)
                else:
                    self.assertIsNotNone(actual.error)


class ClassifyExceptionTest(unittest.TestCase):
    def test_classify_exception(self):
        key = paramiko.RSAKey.generate(1024)
        cases = [
            (paramiko.BadHostKeyException("h", key, key), "HOSTKEY"),
            (UnknownHostKeyException("h"), "HOSTKEY"),
            (InvalidHostKey("line", ValueError("bad")), "HOSTKEY"),
            # A subclass of SSHException, so this also checks the order of the checks.
            (paramiko.AuthenticationException("refused"), "AUTH"),
            (invoke.CommandTimedOut(invoke.Result(), 30), "TRANSIENT_TIMEOUT"),
            # A subclass of OSError.
            (socket.timeout("timed out"), "TRANSIENT_TIMEOUT"),
            (NoValidConnectionsError({("h", 22): OSError("refused")}), "TRANSIENT_CONNECT"),
            (paramiko.SSHException("reset"), "TRANSIENT_CONNECT"),
            (OSError("unreachable"), "TRANSIENT_CONNECT"),
            (ValueError("other"), "TRANSIENT_OTHER"),
        ]
        for exception, expected in cases:
            with self.subTest(msg=type(exception).__name__):
                self.assertEqual(expected, classify_exception(exception))


class LocalRunnerTest(unittest.TestCase):
    def test_script_timeout(self):
        with mock.patch.object(lock_runner, "LOCK_OPERATION_TIMEOUT", 0.1):
            result = LocalRunner().run(ACQUIRE, ["sleep", "5"])
        self.assertEqual("TRANSIENT_TIMEOUT", result.result)
        self.assertIn("TimeoutExpired", result.error)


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
