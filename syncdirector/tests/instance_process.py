# This software is released under the Revised BSD License.
# See LICENSE for details
#
# Copyright (c) 2019-2026, Ryan Chapin, https://www.ryanchapin.com
# All rights reserved.

import json
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

import syncdirector
import syncdirector.lib.config as cfg

REPO_ROOT = str(Path(syncdirector.__file__).resolve().parent.parent)

WAIT_TIMEOUT_ENV_VAR = "SYNCDIRECTORINTTEST_WAITFOR_TIMEOUT_SECONDS"


def wait_timeout(seconds: float) -> float:
    """
    How long a test waits for something that should happen: `seconds`, or the env var's value if
    it is longer. A person paused in a debugger, in the test or in the instance under test, would
    otherwise fail the test when nothing has gone wrong. Not for a timeout that a test asserts on.
    """
    override = os.environ.get(WAIT_TIMEOUT_ENV_VAR)
    return max(seconds, float(override)) if override else seconds


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def write_config(path: str, app_config: Dict[str, Any]) -> str:
    with open(path, "w") as fh:
        yaml.safe_dump(app_config, fh)
    return path


class InstanceProcess:
    """
    A syncdirector instance under test, run as a separate OS process as it is deployed, with its
    JSON log lines written to a file the test reads.
    """

    def __init__(
        self,
        config_path: str,
        log_path: str,
        home_dir: Optional[str] = None,
        run_once: bool = True,
        dry_run: bool = False,
        extra_env: Optional[Dict[str, str]] = None,
    ) -> None:
        env = {k: v for k, v in os.environ.items() if not k.startswith(f"{cfg.ENV_VAR_PREFIX}_")}
        env[cfg.CONFIG_ENV_VAR_KEY] = config_path
        env[cfg.RUNONCE_ENV_VAR_KEY] = "1" if run_once else "0"
        env[cfg.DRYRUN_ENV_VAR_KEY] = "1" if dry_run else "0"
        env.update(extra_env or {})
        if home_dir is not None:
            env["HOME"] = home_dir
        self.log_path = log_path
        self.log_fh = open(log_path, "w")
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "syncdirector.main"],
            cwd=REPO_ROOT,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=self.log_fh,
            stderr=subprocess.STDOUT,
        )

    @property
    def pid(self) -> int:
        return self.proc.pid

    def signal(self, sig: signal.Signals) -> None:
        self.proc.send_signal(sig)

    def wait(self, timeout: float) -> int:
        try:
            return self.proc.wait(timeout=timeout)
        finally:
            if self.proc.returncode is not None:
                self.log_fh.close()

    def kill(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait()
        self.log_fh.close()

    def logs(self) -> List[Dict[str, Any]]:
        retval = []
        with open(self.log_path) as fh:
            for line in fh:
                try:
                    retval.append(json.loads(line))
                except ValueError:
                    # A traceback, or a line still being written.
                    retval.append(dict(message=line.rstrip("\n")))
        return retval

    def messages(self, message: str, **fields) -> List[Dict[str, Any]]:
        return [
            e
            for e in self.logs()
            if e.get("message") == message and all(e.get(k) == v for k, v in fields.items())
        ]

    def wait_for_log(self, message: str, timeout: float = 30, **fields) -> Dict[str, Any]:
        deadline = time.monotonic() + wait_timeout(timeout)
        while True:
            found = self.messages(message, **fields)
            if found:
                return found[0]
            if self.proc.poll() is not None and not self.messages(message, **fields):
                raise AssertionError(
                    f"instance exited with {self.proc.returncode} before logging {message!r}; "
                    f"log={self.log_path}"
                )
            if time.monotonic() >= deadline:
                raise AssertionError(f"timed out waiting for log {message!r}; log={self.log_path}")
            time.sleep(0.05)
