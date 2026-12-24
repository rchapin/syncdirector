# This software is released under the Revised BSD License.
# See LICENSE for details
#
# Copyright (c) 2019, Ryan Chapin, https//:www.ryanchapin.com
# All rights reserved.

import os
import random
import time
from dataclasses import dataclass
from datetime import datetime
from threading import Event
from typing import Callable, List, Optional, Union

import syncdirector.lib.metrics as metrics
from syncdirector.lib.config import AppConfig, JobConfig, LocalLock, RemoteLock
from syncdirector.lib.enums import JobOutcome
from syncdirector.lib.lock_runner import (
    AUTH,
    HOSTKEY,
    AttemptResult,
    LockRunner,
    Operation,
)
from syncdirector.lib.lock_scripts import LockFileContents, acquire_argv, release_argv
from syncdirector.lib.logging import Logger

Lock = Union[LocalLock, RemoteLock]

# acquire results retried until acquire_timeout; transient results are too. Every other result
# usually needs a person, and fails the job rather than holding up the instance's later jobs.
ACQUIRE_RETRIED = {"HELD", "BUSY", "ERROR_MUTEX"}

# release results that end the release without it removing the lock file: the lock is not ours,
# which is the state release exists to reach.
RELEASE_NOT_OURS = {"NOTOURS", "ABSENT"}

# release results that give up at once, with the releases_given_up_total reason.
RELEASE_GIVE_UP = {
    "ERROR_PERM": "PERM",
    "ERROR_NOTFILE": "NOTFILE",
    "ERROR_MUTEXNOTFILE": "MUTEXNOTFILE",
    HOSTKEY: "HOSTKEY",
}

BUSY_HINT = (
    "check that flock is installed and works on the lock host, and whether a process still holds "
    "the mutex (fuser <path>.mutex)"
)
HINTS = {
    "BUSY": BUSY_HINT,
    HOSTKEY: "check the service user's ~/.ssh/known_hosts for the lock host's key",
    AUTH: "check the key and the lock host's authorized_keys",
}

Sleep = Callable[[float], None]


def jittered(seconds: int) -> float:
    # Keeps waiters on the same schedule from all retrying at once.
    return seconds * random.uniform(0.9, 1.1)


@dataclass
class LockState:
    lock: Lock
    lock_host: str
    # The op of the attempt running now, if any, so that the main thread can tell at the shutdown
    # cap whether an attempt may yet change the lock file.
    in_progress: Optional[Operation] = None
    # Confirmed by ACQUIRED. Only such a lock is ever released.
    acquired: bool = False
    # Its release has ended: released, not ours, or given up.
    release_done: bool = False

    @property
    def path(self) -> str:
        return self.lock.path


class JobLocks:
    """
    Acquires a run's locks in lock key order and releases the ones it acquired. The lock states
    are written only by the job thread; the main thread only reads them.
    """

    def __init__(
        self,
        logger: Logger,
        config: AppConfig,
        job: JobConfig,
        token: str,
        mode: str,
        shutdown: Event,
        runner_for: Callable[[Lock], LockRunner],
        sleep: Sleep = time.sleep,
    ) -> None:
        self.logger = logger
        self.config = config
        self.job = job
        self.token = token
        self.mode = mode
        self.shutdown = shutdown
        self.runner_for = runner_for
        self.sleep = sleep
        # Every instance acquires a job's locks in the same order, so that jobs listing the same
        # locks in a different order cannot deadlock.
        self.states = [
            LockState(lock=lock, lock_host=config.lock_key(lock)[0])
            for lock in sorted(job.locks, key=config.lock_key)
        ]

    # Helpers ------------------------------------------------------------------

    def labels(self, state: LockState) -> dict:
        return dict(
            instance_id=self.config.instance_id,
            job_id=self.job.id,
            lock_host=state.lock_host,
            lock_path=state.path,
        )

    def lock_logger(self, state: LockState) -> Logger:
        retval = self.logger.bind(
            token=self.token, lock_host=state.lock_host, lock_path=state.path
        )
        if isinstance(state.lock, RemoteLock):
            host = self.config.hosts[state.lock.host]
            retval = retval.bind(host_entry=state.lock.host, address=host.address, port=host.port)
        return retval

    def contents(self) -> str:
        return LockFileContents(
            token=self.token,
            instance_id=self.config.instance_id,
            job_id=self.job.id,
            hostname=self.config.local_host,
            pid=os.getpid(),
            acquired_at=datetime.now().astimezone().isoformat(timespec="seconds"),
            mode=self.mode,
        ).render()

    def attempt(self, state: LockState, op: Operation) -> AttemptResult:
        if op == Operation.ACQUIRE:
            argv = acquire_argv(state.path, self.token, self.contents())
        else:
            argv = release_argv(state.path, self.token)
        state.in_progress = op
        try:
            result = self.runner_for(state.lock).run(op, argv)
            # Recorded before in_progress is cleared, so that the shutdown cap sees the lock either
            # as in progress or as acquired or released, never as neither.
            if op == Operation.ACQUIRE and result.result == "ACQUIRED":
                state.acquired = True
            elif op == Operation.RELEASE and (
                result.result == "RELEASED" or result.result in RELEASE_NOT_OURS
            ):
                state.release_done = True
        finally:
            state.in_progress = None
        metrics.LOCK_ATTEMPTS.labels(**self.labels(state), op=op.value, result=result.result).inc()
        if result.error is not None:
            self.lock_logger(state).warning(
                "lock attempt error", op=op.value, result=result.result, error=result.error
            )
        return result

    def log_result_fields(self, result: AttemptResult) -> dict:
        retval = dict(last_result=result.result)
        if result.result == "HELD":
            retval["holder"] = result.output
        if result.error is not None:
            retval["error"] = result.error
        hint = HINTS.get(result.result)
        if hint is not None:
            retval["hint"] = hint
        return retval

    # Acquire ------------------------------------------------------------------

    def acquire_all(self) -> Optional[JobOutcome]:
        """
        Acquires every lock in order. Returns None once all are acquired, or the job's outcome if
        it is to be skipped. A lock not confirmed by ACQUIRED is left as it is, and may hold this
        run's token.
        """
        for state in self.states:
            outcome = self.acquire(state)
            if outcome is not None:
                return outcome
        return None

    def acquire(self, state: LockState) -> Optional[JobOutcome]:
        logger = self.lock_logger(state)
        lock = state.lock
        first_attempt = time.monotonic()
        deadline = first_attempt + lock.acquire_timeout

        def waited() -> None:
            metrics.LOCK_WAIT.labels(**self.labels(state)).observe(time.monotonic() - first_attempt)

        def stopped_by_shutdown() -> JobOutcome:
            waited()
            logger.info("lock wait stopped by shutdown")
            return JobOutcome.SHUTDOWN

        if self.shutdown.is_set():
            # No attempt is made, so there is no wait to observe.
            logger.info("lock attempt stopped by shutdown")
            return JobOutcome.SHUTDOWN

        while True:
            result = self.attempt(state, Operation.ACQUIRE)
            if result.result == "ACQUIRED":
                waited()
                logger.info("lock acquired")
                return None

            if result.result not in ACQUIRE_RETRIED and not result.is_transient:
                waited()
                # An ERROR WRITE may come after the mv, so the lock file may hold our token.
                logger.error(
                    "lock acquire error; job skipped, and the lock is left as it is for a person",
                    **self.log_result_fields(result),
                )
                return JobOutcome.ACQUIRE_ERROR

            if result.result == "BUSY":
                logger.info("lock mutex busy", hint=BUSY_HINT)
            else:
                logger.info("waiting for lock", **self.log_result_fields(result))

            remaining = deadline - time.monotonic()
            if remaining > 0:
                if self.shutdown.wait(min(jittered(lock.acquire_wait_time), remaining)):
                    return stopped_by_shutdown()
            if time.monotonic() >= deadline:
                waited()
                metrics.LOCK_WAITS_TIMED_OUT.labels(**self.labels(state)).inc()
                # The last attempt may have written our token before its result was lost.
                logger.error(
                    "lock acquire_timeout reached; job skipped, and the lock is left as it is",
                    acquire_timeout=lock.acquire_timeout,
                    **self.log_result_fields(result),
                )
                return JobOutcome.LOCK_TIMEOUT
            if self.shutdown.is_set():
                return stopped_by_shutdown()

    # Release ------------------------------------------------------------------

    def release_all(self) -> bool:
        """
        Releases every lock this run acquired, in reverse order. Returns True if a release gave
        up, leaving its lock for a person.
        """
        gave_up = False
        for state in reversed(self.states):
            if state.acquired and not state.release_done:
                if not self.release(state):
                    gave_up = True
        return gave_up

    def release(self, state: LockState) -> bool:
        """Returns False if the release gave up."""
        logger = self.lock_logger(state)
        lock = state.lock
        deadline = time.monotonic() + lock.release_timeout

        while True:
            result = self.attempt(state, Operation.RELEASE)
            if result.result == "RELEASED":
                logger.info("lock released")
                return True

            if result.result in RELEASE_NOT_OURS:
                logger.warning("lock to release is not ours", result=result.result)
                return True

            reason = RELEASE_GIVE_UP.get(result.result)
            if reason is None:
                # AUTH is retried here, unlike in acquire, where it fails fast: no later run
                # releases this run's token, so giving up at once abandons the lock, and the same
                # key logged in to acquire it, so a refused login is far less likely than an
                # auth_timeout on a loaded lock host. A key revoked in between runs out
                # release_timeout and gives up with reason TIMEOUT, the same end state as failing
                # fast.
                remaining = deadline - time.monotonic()
                if remaining > 0:
                    logger.info("retrying lock release", **self.log_result_fields(result))
                    # Shutdown does not interrupt the wait: the shutdown cap bounds it.
                    self.sleep(min(jittered(lock.release_wait_time), remaining))
                if time.monotonic() < deadline:
                    continue
                reason = "TIMEOUT"

            state.release_done = True
            metrics.RELEASES_GIVEN_UP.labels(**self.labels(state), reason=reason).inc()
            logger.error(
                "release gave up; the lock is left holding this run's token for a person",
                reason=reason,
                **self.log_result_fields(result),
            )
            return False

    def unfinished(self) -> List[LockState]:
        """
        The locks this run may still hold: acquired and not yet released, or with an acquire
        attempt running, which may yet write the run's token.
        """
        return [
            s
            for s in self.states
            if (s.acquired and not s.release_done) or s.in_progress == Operation.ACQUIRE
        ]
