# This software is released under the Revised BSD License.
# See LICENSE for details
#
# Copyright (c) 2019-2026, Ryan Chapin, https://www.ryanchapin.com
# All rights reserved.

import codecs
import os
import signal
import subprocess
import time
from dataclasses import dataclass
from enum import Enum
from threading import Event, Thread
from typing import IO, Optional

import syncdirector.lib.metrics as metrics
from syncdirector.lib.logging import Logger, LogStreamer

# Internal constant, overridden by tests.
KILL_WAIT = 5

POLL_INTERVAL = 0.5
GROUP_PROBE_INTERVAL = 0.05
READ_SIZE = 64 * 1024


class ActionStatus(Enum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    # Killed on shutdown, and its process group is empty. Not an action failure.
    SHUTDOWN = "shutdown"
    # Its process group may still have members: the job must leave its locks.
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class ActionResult:
    status: ActionStatus
    # The action_failures_total reason, for FAILED: exit_code, left_processes, or start_error.
    reason: Optional[str] = None
    returncode: Optional[int] = None


def group_alive(pgid: int) -> bool:
    # A pgid cannot be reused while any member of the group is alive, so the probe is sound.
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # A member we may not signal is still a member.
        return True
    return True


def read_stream(pipe: IO[bytes], streamer: LogStreamer) -> None:
    """
    Logs a pipe's output until EOF. A reader that stopped draining its pipe would block the
    command once the pipe buffer fills, so nothing here may stop the loop but EOF or a read error.
    """
    # A command's output is not guaranteed to be valid UTF-8.
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    try:
        while True:
            try:
                chunk = pipe.read1(READ_SIZE)
            except Exception:
                return
            if not chunk:
                break
            try:
                streamer.write(decoder.decode(chunk))
            except Exception:
                pass
        try:
            streamer.write(decoder.decode(b"", final=True))
            streamer.flush()
        except Exception:
            pass
    finally:
        pipe.close()


class ActionRunner:
    """
    Runs a job's actions, one at a time, in the job thread. The job thread both starts and kills
    every action, so that no other thread needs to know which one is running.
    """

    def __init__(self, logger: Logger, instance_id: str, kill_grace: int, shutdown: Event):
        self.logger = logger
        self.instance_id = instance_id
        self.kill_grace = kill_grace
        self.shutdown = shutdown
        # The running action, for the second signal's SIGKILL. Set to None as soon as its group is
        # seen empty, after which the pgid may be reused. Written with no lock: an attribute write
        # cannot be interrupted partway, and the signal handler must take no lock.
        self.proc: Optional[subprocess.Popen] = None

    def run(self, job_id: str, action_id: str, command: str, token: str) -> ActionResult:
        logger = self.logger.bind(job_id=job_id, action_id=action_id, token=token)
        labels = dict(instance_id=self.instance_id, job_id=job_id, action_id=action_id)

        def failed(reason: str, returncode: Optional[int] = None) -> ActionResult:
            metrics.ACTION_FAILURES.labels(**labels, reason=reason).inc()
            return ActionResult(ActionStatus.FAILED, reason, returncode)

        try:
            proc = subprocess.Popen(
                ["/bin/bash", "-c", command],
                start_new_session=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        except Exception as e:
            logger.error("action could not be started", exception=f"{type(e).__name__}: {e}")
            return failed("start_error")

        self.proc = proc
        pgid = proc.pid
        # Set before the try, as the finally removes it and remove raises for a label set that was
        # never created.
        metrics.ACTION_RUNNING_SINCE.labels(**labels).set(time.time())
        try:
            # Everything after Popen that can raise is in this try, so that an exception kills the
            # action rather than releasing its locks while it runs.
            try:
                logger.info("action start", pgid=pgid)
                for pipe, component in ((proc.stdout, "stdout"), (proc.stderr, "stderr")):
                    # Daemon threads, never joined: a process that left the group can hold the
                    # pipe open, and the reader would never see EOF.
                    Thread(
                        target=read_stream,
                        args=(pipe, LogStreamer(logger, component)),
                        daemon=True,
                    ).start()

                while proc.poll() is None:
                    if self.shutdown.wait(POLL_INTERVAL):
                        logger.info("killing action on shutdown", pgid=pgid)
                        if self.kill(logger, proc):
                            return ActionResult(ActionStatus.SHUTDOWN)
                        return ActionResult(ActionStatus.UNKNOWN)

                returncode = proc.returncode
                if group_alive(pgid):
                    # A background process left running may still be working on the shared data.
                    logger.error("action exited and left processes in its group", pgid=pgid)
                    metrics.ACTION_FAILURES.labels(**labels, reason="left_processes").inc()
                    if self.kill(logger, proc):
                        return ActionResult(ActionStatus.FAILED, "left_processes", returncode)
                    return ActionResult(ActionStatus.UNKNOWN)
            except Exception:
                # Its group not yet seen empty, so it may still be running.
                logger.exception("exception while running action", pgid=pgid)
                if self.kill(logger, proc):
                    raise
                return ActionResult(ActionStatus.UNKNOWN)

            self.proc = None
            logger.info("action end", returncode=returncode)
            if returncode != 0:
                return failed("exit_code", returncode)
            return ActionResult(ActionStatus.SUCCEEDED, returncode=returncode)
        finally:
            metrics.ACTION_RUNNING_SINCE.remove(*labels.values())

    def kill(self, logger: Logger, proc: subprocess.Popen) -> bool:
        """
        TERM, then KILL, the action's process group. Returns True once the group is empty, which
        is the only proof that the action has stopped.
        """
        pgid = proc.pid
        for sig, wait in ((signal.SIGTERM, self.kill_grace), (signal.SIGKILL, KILL_WAIT)):
            try:
                os.killpg(pgid, sig)
            except ProcessLookupError:
                pass
            except Exception as e:
                logger.error("killing action failed", pgid=pgid, signal=sig.name, exception=str(e))
            if self.wait_group_empty(proc, wait):
                return True
        logger.error("action's process group did not exit after KILL; outcome unknown", pgid=pgid)
        return False

    def wait_group_empty(self, proc: subprocess.Popen, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while True:
            # A zombie leader is still a member of the group, so reap it first.
            proc.poll()
            if not group_alive(proc.pid):
                self.proc = None
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(GROUP_PROBE_INTERVAL)
