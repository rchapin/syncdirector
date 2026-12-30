# This software is released under the Revised BSD License.
# See LICENSE for details
#
# Copyright (c) 2019-2026, Ryan Chapin, https://www.ryanchapin.com
# All rights reserved.

import fcntl
import os
import signal
import stat
import threading
import time
import uuid
from types import FrameType
from typing import Dict, List, Optional

from apscheduler import events
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from prometheus_client import start_http_server

import syncdirector.lib.metrics as metrics
from syncdirector.lib.actions import ActionRunner, ActionStatus, group_alive
from syncdirector.lib.config import AppConfig, EnvSettings, JobConfig, Lock
from syncdirector.lib.enums import JobOutcome
from syncdirector.lib.lock_runner import LocalRunner, LockRunner, Operation, RemoteRunner
from syncdirector.lib.locks import JobLocks
from syncdirector.lib.logging import Logger

RUNONCE_JOB_ID = "runonce"
CRON_JOB_ID = "cron"
WAIT_LOOP_INTERVAL = 0.1


class SyncDirector:
    """
    One instance: its scheduler, its ticks, and the jobs in each tick. The main thread runs the
    lifecycle in run(); ticks run in the scheduler's worker threads.
    """

    def __init__(self, logger: Logger, env: EnvSettings, config: AppConfig) -> None:
        self.logger = logger.bind(instance_id=config.instance_id)
        self.env = env
        self.config = config
        self.run_once = env.run_once or env.dry_run
        self.mode = "dry-run" if env.dry_run else "run"

        # The job thread waits on it, so that a shutdown interrupts a lock wait. The main thread
        # only polls it with is_set(): set(), clear(), and wait() take the event's non-reentrant
        # lock, and a signal handler that set() it while the main thread held that lock would
        # deadlock.
        self.shutdown = threading.Event()
        # A plain boolean, written only by the SIGHUP handler and the main thread, with no lock: a
        # signal handler must not block on a lock the main thread holds, and an attribute read or
        # write cannot be interrupted partway. Do not replace it with an Event or a locked
        # wrapper.
        self.tick_requested = False
        # Set by the scheduler listener when the run-once tick ends; a plain boolean for the same
        # reason.
        self.tick_ended = False

        # Taken with acquire(blocking=False), so that a cron tick and a SIGHUP tick, in different
        # worker threads, cannot both run.
        self.tick_lock = threading.Lock()
        self.outcomes: List[JobOutcome] = []
        # The locks of the job running now, read by the main thread at the shutdown cap.
        self.job_locks: Optional[JobLocks] = None

        self.action_runner = ActionRunner(
            self.logger, config.instance_id, config.kill_grace, self.shutdown
        )
        self.remote_runners: Dict[str, RemoteRunner] = {}
        self.local_runner = LocalRunner()
        self.scheduler: Optional[BackgroundScheduler] = None
        self.metrics_server = None
        self.pid_fd: Optional[int] = None

    # Signal handlers ----------------------------------------------------------

    def handle_shutdown_signal(self, signal_number: int, _frame: Optional[FrameType]) -> None:
        # Python runs a handler in the main thread, between two bytecodes of whatever it was
        # running, so a handler only sets the shutdown event; only the second signal does more.
        try:
            if self.shutdown.is_set():
                self.exit_now()
            self.shutdown.set()
        except Exception as e:
            self.logger.exception("exception in signal handler", exception=e)

    def handle_sighup(self, _signal_number: int, _frame: Optional[FrameType]) -> None:
        try:
            self.tick_requested = True
        except Exception as e:
            self.logger.exception("exception in signal handler", exception=e)

    def exit_now(self) -> None:
        """The second SIGTERM or SIGINT: kill a running action's group and exit, leaving locks."""
        proc = self.action_runner.proc
        # Once the leader is reaped and the group is empty, the pgid may belong to an unrelated
        # process group, so only a recorded Popen whose group may still have members is killed.
        if proc is not None and (proc.returncode is None or group_alive(proc.pid)):
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        os._exit(1)

    # Lifecycle ----------------------------------------------------------------

    def run(self) -> int:
        """Runs the instance until it shuts down, or its run-once tick ends. Returns the exit code."""
        signal.signal(signal.SIGTERM, self.handle_shutdown_signal)
        signal.signal(signal.SIGINT, self.handle_shutdown_signal)
        signal.signal(signal.SIGHUP, self.handle_sighup)

        self.logger.info(
            "starting",
            mode=self.mode,
            run_once=self.run_once,
            local_host=self.config.local_host,
            shutdown_timeout=self.config.shutdown_timeout,
            kill_grace=self.config.kill_grace,
            metrics_linger=self.config.metrics.linger,
        )
        for name in self.config.unused_hosts():
            self.logger.warning("hosts entry is not used by any lock", host_entry=name)

        if not self.take_pid_file():
            return 1

        if self.shutdown.is_set():
            self.logger.info("shutdown requested before start-up finished; nothing to stop")
            return 0

        if not self.start_metrics():
            return 1

        self.wait(self.start_scheduler())

        if not self.shutdown.is_set():
            # The run-once tick has ended.
            self.finish()
            return self.run_once_exit_code()

        shutdown_at = time.monotonic()
        shutdown_timeout = self.config.shutdown_timeout
        self.logger.info("shutting down", shutdown_timeout=shutdown_timeout)
        while self.tick_lock.locked() and time.monotonic() - shutdown_at < shutdown_timeout:
            if self.tick_requested:
                self.tick_requested = False
                self.logger.info("SIGHUP ignored during shutdown")
            time.sleep(WAIT_LOOP_INTERVAL)
        if self.tick_lock.locked():
            self.shutdown_cap()
        self.finish()
        return self.run_once_exit_code() if self.run_once else 0

    def take_pid_file(self) -> bool:
        path = os.path.join(
            self.config.pid_file_dir, f"syncdirector-{self.config.instance_id}.pid"
        )
        logger = self.logger.bind(pid_file=path)
        try:
            # Not truncated: another live instance's pid must be left as it is. O_NONBLOCK keeps a
            # FIFO at the path from blocking the open. O_NOFOLLOW stops a symlink placed at the path
            # from redirecting the truncate and write to another file.
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NONBLOCK | os.O_NOFOLLOW, 0o644)
        except OSError as e:
            logger.error("cannot open pid file", exception=str(e))
            return False
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                logger.error("pid file is not a regular file")
                os.close(fd)
                return False
            # The kernel drops the flock however the process dies, so a pid file left by a crash,
            # or holding a pid now used by another process, does not stop the next start.
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            logger.error("another instance with this instance_id is running")
            os.close(fd)
            return False
        except OSError as e:
            logger.error("cannot lock pid file", exception=str(e))
            os.close(fd)
            return False
        # The pid file is never deleted: a start that opened it just before it was deleted would
        # lock the deleted file while another start locked a new one.
        try:
            os.ftruncate(fd, 0)
            os.write(fd, f"{os.getpid()}\n".encode())
        except OSError as e:
            logger.error("cannot write pid file", exception=str(e))
            os.close(fd)
            return False
        self.pid_fd = fd
        logger.info("pid file taken")
        return True

    def start_metrics(self) -> bool:
        # A labelled counter has no series until its first inc(), and an alert or increase()
        # needs the series at 0 to see the first job start or end with an outcome.
        for job in self.config.jobs:
            metrics.JOBS_STARTED.labels(instance_id=self.config.instance_id, job_id=job.id)
            for outcome in JobOutcome:
                metrics.JOBS.labels(
                    instance_id=self.config.instance_id, job_id=job.id, outcome=outcome.value
                )
        addr, port = self.config.metrics.addr, self.config.metrics.port
        try:
            # Binds and listens before it returns.
            self.metrics_server, _ = start_http_server(port=port, addr=addr)
        except OSError as e:
            self.logger.error(f"metrics port bind failed: {addr}:{port} {e.strerror or e}")
            return False
        self.logger.info("metrics server started", address=addr, port=port)
        return True

    def start_scheduler(self) -> BackgroundScheduler:
        # A tick that fires late still runs, and several missed ticks become one.
        tz = self.config.tz()
        scheduler = BackgroundScheduler(
            timezone=tz,
            job_defaults=dict(misfire_grace_time=None, coalesce=True, max_instances=1),
        )
        self.scheduler = scheduler
        scheduler.add_listener(self.on_max_instances, events.EVENT_JOB_MAX_INSTANCES)
        scheduler.add_listener(
            self.on_job_done, events.EVENT_JOB_EXECUTED | events.EVENT_JOB_ERROR
        )
        if self.run_once:
            scheduler.add_job(self.tick, id=RUNONCE_JOB_ID)
        else:
            # The trigger takes the host's zone when it is built without one, whatever the
            # scheduler's timezone.
            scheduler.add_job(
                self.tick,
                CronTrigger.from_crontab(self.config.cron_schedule, timezone=tz),
                id=CRON_JOB_ID,
            )
        scheduler.start()
        self.logger.info(
            "scheduler started",
            cron_schedule=self.config.cron_schedule,
            timezone=str(scheduler.timezone),
        )
        if not self.run_once:
            self.log_next_run(scheduler)
        return scheduler

    def log_next_run(self, scheduler: BackgroundScheduler) -> None:
        job = scheduler.get_job(CRON_JOB_ID)
        if job is None or job.next_run_time is None:
            return
        self.logger.info("scheduled for next run", next_run=job.next_run_time.isoformat())

    def wait(self, scheduler: BackgroundScheduler) -> None:
        """The main thread's wait loop, until a shutdown or the end of the run-once tick."""
        while not self.shutdown.is_set():
            if self.run_once and self.tick_ended:
                return
            if self.tick_requested:
                self.tick_requested = False
                if self.run_once:
                    self.logger.info("SIGHUP ignored in run-once mode")
                else:
                    self.logger.info("running a tick on SIGHUP")
                    # In a worker thread, so that the main thread stays free to enforce
                    # shutdown_timeout.
                    scheduler.add_job(self.tick)
            time.sleep(WAIT_LOOP_INTERVAL)

    def shutdown_cap(self) -> None:
        """shutdown_timeout was reached with the tick still running: leave its locks and exit."""
        job_locks = self.job_locks
        if job_locks is not None:
            for state in job_locks.unfinished():
                if state.in_progress == Operation.RELEASE:
                    # That attempt may already have removed the lock file.
                    status = "release in progress"
                elif state.in_progress == Operation.ACQUIRE:
                    # That attempt may yet write the run's token.
                    status = "acquire in progress"
                else:
                    status = "not released"
                # The job thread keeps running through the linger and can still release it.
                job_locks.lock_logger(state).error(
                    f"shutdown_timeout reached; lock {status}, may be left for a person"
                )
                metrics.LOCKS_LEFT.labels(
                    **job_locks.labels(state), reason="shutdown_timeout"
                ).inc()
        self.linger()
        self.stop_metrics()
        # A normal interpreter exit would join the scheduler's worker threads, and hang on a job
        # thread blocked in a network call.
        os._exit(1)

    def finish(self) -> None:
        if self.scheduler is not None:
            self.scheduler.shutdown(wait=False)
        self.linger()
        self.stop_metrics()
        self.logger.info("exiting")

    def linger(self) -> None:
        # So that a scrape can collect the final counts.
        self.logger.info("metrics server lingering", seconds=self.config.metrics.linger)
        time.sleep(self.config.metrics.linger)
        if self.tick_requested:
            self.logger.info("SIGHUP ignored during shutdown")

    def stop_metrics(self) -> None:
        if self.metrics_server is not None:
            self.metrics_server.shutdown()
            self.metrics_server.server_close()
            self.metrics_server = None

    def run_once_exit_code(self) -> int:
        ran_every_job = len(self.outcomes) == len(self.config.jobs)
        if ran_every_job and all(o == JobOutcome.SUCCEEDED for o in self.outcomes):
            return 0
        return 1

    # Scheduler listeners ------------------------------------------------------

    def on_max_instances(self, event) -> None:
        self.logger.warning("tick skipped: the previous tick is still running")
        metrics.TICKS_SKIPPED.labels(
            instance_id=self.config.instance_id, reason="in_progress"
        ).inc()
        if self.scheduler is not None and not self.shutdown.is_set():
            self.log_next_run(self.scheduler)

    def on_job_done(self, event) -> None:
        if event.job_id == RUNONCE_JOB_ID:
            self.tick_ended = True
        elif self.scheduler is not None and not self.shutdown.is_set():
            # A SIGHUP tick does not move the cron job's next run, but is logged the same way, so
            # that every tick's end says when the next one is.
            self.log_next_run(self.scheduler)

    # Tick and job -------------------------------------------------------------

    def tick(self) -> None:
        # A cron tick can fire before finish() stops the scheduler, and
        # scheduler.shutdown(wait=False) does not cancel a tick already queued in the executor.
        if self.shutdown.is_set():
            self.logger.info("tick skipped: shutting down")
            return
        if not self.tick_lock.acquire(blocking=False):
            self.logger.warning("tick skipped: another tick is in progress")
            metrics.TICKS_SKIPPED.labels(
                instance_id=self.config.instance_id, reason="in_progress"
            ).inc()
            return
        try:
            self.outcomes = []
            for job in self.config.jobs:
                # A failed or skipped job does not stop the next.
                self.outcomes.append(self.run_job(job))
        finally:
            self.tick_lock.release()

    def runner_for(self, lock: Lock) -> LockRunner:
        if lock.type == "local":
            return self.local_runner
        runner = self.remote_runners.get(lock.host)
        if runner is None:
            runner = RemoteRunner(self.config.hosts[lock.host], self.config.ssh_key(lock.host))
            self.remote_runners[lock.host] = runner
        return runner

    def run_job(self, job: JobConfig) -> JobOutcome:
        token = str(uuid.uuid4())
        logger = self.logger.bind(job_id=job.id, token=token)
        logger.info("job start", mode=self.mode)
        metrics.JOBS_STARTED.labels(instance_id=self.config.instance_id, job_id=job.id).inc()
        start = time.monotonic()
        job_locks = JobLocks(
            logger=logger,
            config=self.config,
            job=job,
            token=token,
            mode=self.mode,
            shutdown=self.shutdown,
            runner_for=self.runner_for,
        )
        self.job_locks = job_locks
        outcome = JobOutcome.EXCEPTION
        unknown = False
        try:
            skipped = job_locks.acquire_all()
            if skipped is None:
                outcome, unknown = self.run_actions(logger, job, token)
            else:
                outcome = skipped
        except Exception as e:
            # Outside a lock attempt and outside an action, so a bug.
            logger.exception("exception in job", exception=e)
            outcome = JobOutcome.EXCEPTION
        finally:
            if unknown:
                # The action may still be running, and releasing would let another instance run
                # alongside it.
                for state in job_locks.states:
                    if state.acquired:
                        job_locks.lock_logger(state).error(
                            "action outcome unknown; lock left for a person"
                        )
                        metrics.LOCKS_LEFT.labels(
                            **job_locks.labels(state), reason="unknown_outcome"
                        ).inc()
                outcome = JobOutcome.LOCK_LEFT
            elif job_locks.release_all():
                outcome = JobOutcome.LOCK_LEFT
            metrics.JOB_DURATION.labels(self.config.instance_id, job.id).observe(
                time.monotonic() - start
            )
            metrics.JOBS.labels(
                instance_id=self.config.instance_id, job_id=job.id, outcome=outcome.value
            ).inc()
            logger.info("job end", outcome=outcome.value)
        return outcome

    def run_actions(self, logger: Logger, job: JobConfig, token: str) -> tuple[JobOutcome, bool]:
        """Returns the job's outcome, and whether an action's outcome is unknown."""
        for action in job.actions:
            if self.shutdown.is_set():
                logger.info("shutdown; not starting the next action", action_id=action.id)
                return JobOutcome.SHUTDOWN, False
            command = action.command
            if self.env.dry_run:
                logger.info("dry-run; not running the action's command", action_id=action.id)
                # Replaced, so that a dry-run runs only an echo, through the same path as a real
                # command.
                command = f'echo "syncdirector dry-run {job.id}/{action.id}"'
            result = self.action_runner.run(job.id, action.id, command, token)
            if result.status == ActionStatus.UNKNOWN:
                return JobOutcome.LOCK_LEFT, True
            if result.status == ActionStatus.SHUTDOWN:
                return JobOutcome.SHUTDOWN, False
            if result.status == ActionStatus.FAILED:
                logger.error(
                    "action failed; aborting the job",
                    action_id=action.id,
                    reason=result.reason,
                    returncode=result.returncode,
                )
                return JobOutcome.ACTION_FAILED, False
        return JobOutcome.SUCCEEDED, False
