# This software is released under the Revised BSD License.
# See LICENSE for details
#
# Copyright (c) 2019-2026, Ryan Chapin, https://www.ryanchapin.com
# All rights reserved.

import shlex
import socket
import subprocess
from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import Enum
from typing import List, Optional, Tuple

import invoke
import paramiko
from fabric import Config, Connection
from paramiko.hostkeys import InvalidHostKey

from syncdirector.lib.config import HostConfig

# Internal constants, overridden by tests.
CONNECT_TIMEOUT = 10
LOCK_OPERATION_TIMEOUT = 30


class Operation(Enum):
    ACQUIRE = "acquire"
    RELEASE = "release"


# The status words each script reports, and the ERROR reasons it can give.
STATUSES = {
    Operation.ACQUIRE: {"ACQUIRED", "HELD", "BUSY"},
    Operation.RELEASE: {"RELEASED", "NOTOURS", "ABSENT", "BUSY"},
}
ERROR_REASONS = {
    Operation.ACQUIRE: {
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
    },
    Operation.RELEASE: {"PERM", "MUTEX", "MUTEXNOTFILE", "NOTFILE", "RM", "READ"},
}

HOSTKEY = "HOSTKEY"
AUTH = "AUTH"
TRANSIENT_CONNECT = "TRANSIENT_CONNECT"
TRANSIENT_TIMEOUT = "TRANSIENT_TIMEOUT"
TRANSIENT_OUTPUT = "TRANSIENT_OUTPUT"
TRANSIENT_OTHER = "TRANSIENT_OTHER"


@dataclass(frozen=True)
class AttemptResult:
    """
    The result of one acquire or release attempt. `result` is the value of lock_attempts_total's
    result label: the status word, ERROR_<reason>, HOSTKEY, AUTH, or TRANSIENT_*.
    """

    result: str
    # The script's output before its status line: the holder's lock file contents for HELD.
    output: str = ""
    # What was wrong, for the log, when result is HOSTKEY, AUTH, or TRANSIENT_*.
    error: Optional[str] = None

    @property
    def is_transient(self) -> bool:
        return self.result.startswith("TRANSIENT_")


def parse_output(op: Operation, returncode: int, stdout: str) -> AttemptResult:
    """Classifies a script run that completed. A non-zero exit or bad output is transient."""
    if returncode != 0:
        return AttemptResult(TRANSIENT_OUTPUT, stdout, f"script exited {returncode}")
    lines = stdout.rstrip("\n").split("\n")
    status = lines[-1].strip()
    output = "\n".join(lines[:-1])
    if status in STATUSES[op]:
        return AttemptResult(status, output)
    word, _, reason = status.partition(" ")
    if word == "ERROR" and reason in ERROR_REASONS[op]:
        return AttemptResult(f"ERROR_{reason}", output)
    return AttemptResult(TRANSIENT_OUTPUT, stdout, f"unparseable status line {status!r}")


class LockRunner(ABC):
    """Runs one lock script on a lock host, once, and classifies the result."""

    @abstractmethod
    def run(self, op: Operation, argv: List[str]) -> AttemptResult:
        pass


class LocalRunner(LockRunner):

    def run_raw(self, argv: List[str]) -> Tuple[int, str]:
        result = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=LOCK_OPERATION_TIMEOUT,
            # So that a terminal's Ctrl-C does not stop the script partway.
            start_new_session=True,
        )
        return result.returncode, result.stdout

    def run(self, op: Operation, argv: List[str]) -> AttemptResult:
        try:
            returncode, stdout = self.run_raw(argv)
        except subprocess.TimeoutExpired as e:
            return AttemptResult(TRANSIENT_TIMEOUT, error=f"{type(e).__name__}: {e}")
        except Exception as e:
            return AttemptResult(TRANSIENT_OTHER, error=f"{type(e).__name__}: {e}")
        return parse_output(op, returncode, stdout)


class UnknownHostKeyException(paramiko.SSHException):
    """The lock host is not in known_hosts."""


class RejectUnknownHostKeyPolicy(paramiko.RejectPolicy):
    # paramiko.RejectPolicy raises a plain SSHException, which cannot be told from a transient one.
    def missing_host_key(self, client, hostname, key):
        raise UnknownHostKeyException(
            f"host key for {hostname} not found in known_hosts ({key.get_name()})"
        )


class RemoteRunner(LockRunner):
    """
    Opens a new connection for each attempt, runs the one script, and closes it. Everything about
    how the lock host is reached comes from its hosts entry: no SSH or Fabric config file, SSH
    agent, or default key is used, and the host key must already be in known_hosts.
    """

    def __init__(
        self, host: HostConfig, pkey: paramiko.PKey, known_hosts_path: Optional[str] = None
    ) -> None:
        self.host = host
        self.pkey = pkey
        # None is the service user's ~/.ssh/known_hosts.
        self.known_hosts_path = known_hosts_path

    def connect(self) -> Connection:
        conn = Connection(
            host=self.host.address,
            user=self.host.user,
            port=self.host.port,
            # No Fabric, Invoke, or SSH config file is loaded.
            config=Config(lazy=True),
            connect_kwargs=dict(
                pkey=self.pkey,
                allow_agent=False,
                look_for_keys=False,
                timeout=CONNECT_TIMEOUT,
                banner_timeout=CONNECT_TIMEOUT,
                auth_timeout=CONNECT_TIMEOUT,
                channel_timeout=CONNECT_TIMEOUT,
            ),
        )
        # Fabric loads no host keys and accepts unknown ones.
        conn.client.load_system_host_keys(self.known_hosts_path)
        conn.client.set_missing_host_key_policy(RejectUnknownHostKeyPolicy())
        return conn

    def run_raw(self, argv: List[str]) -> Tuple[int, str]:
        conn = self.connect()
        try:
            # The remote user's login shell parses the POSIX quoting.
            result = conn.run(
                shlex.join(argv),
                hide=True,
                in_stream=False,
                warn=True,
                timeout=LOCK_OPERATION_TIMEOUT,
            )
            return result.exited, result.stdout
        finally:
            conn.close()

    def run(self, op: Operation, argv: List[str]) -> AttemptResult:
        try:
            returncode, stdout = self.run_raw(argv)
        except Exception as e:
            return AttemptResult(classify_exception(e), error=f"{type(e).__name__}: {e}")
        return parse_output(op, returncode, stdout)


def classify_exception(e: Exception) -> str:
    """The result of an attempt that raised. Anything not known to need a person is transient."""
    # Paramiko raises InvalidHostKey for a malformed line anywhere in known_hosts, failing every
    # connection until a person fixes the file.
    if isinstance(e, (paramiko.BadHostKeyException, UnknownHostKeyException, InvalidHostKey)):
        return HOSTKEY
    # Also raised when auth_timeout runs out; the caller decides whether to retry it.
    if isinstance(e, paramiko.AuthenticationException):
        return AUTH
    if isinstance(e, (invoke.CommandTimedOut, socket.timeout)):
        return TRANSIENT_TIMEOUT
    # NoValidConnectionsError is an OSError.
    if isinstance(e, (paramiko.SSHException, OSError)):
        return TRANSIENT_CONNECT
    return TRANSIENT_OTHER
