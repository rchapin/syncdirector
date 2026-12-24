# This software is released under the Revised BSD License.
# See LICENSE for details
#
# Copyright (c) 2019, Ryan Chapin, https//:www.ryanchapin.com
# All rights reserved.

import fcntl
import os
import shutil
import signal
import tempfile
import threading
import time
import unittest
import urllib.request
import uuid
from typing import Any, Dict, List, Optional
from unittest import mock

import structlog
from prometheus_client import REGISTRY
from prometheus_client.parser import text_string_to_metric_families
from structlog.testing import capture_logs

from syncdirector.lib import actions, config
from syncdirector.lib.actions import group_alive
from syncdirector.lib.config import EnvSettings
from syncdirector.lib.enums import JobOutcome
from syncdirector.lib.lock_runner import Operation
from syncdirector.lib.lock_scripts import LockFileContents
from syncdirector.lib.locks import JobLocks
from syncdirector.lib.syncdirector import SyncDirector
from syncdirector.tests.instance_process import InstanceProcess, free_port, write_config

KILL_GRACE = 2
# Long enough for a start-up, a job, and a shutdown.
PROCESS_TIMEOUT = 30


class ExitCalled(Exception):
    pass


def wait_for(condition, timeout: float = 10) -> bool:
    deadline = time.monotonic() + timeout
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
            cron_schedule="0 0 1 1 *",
            pid_file_dir=self.pid_dir,
            kill_grace=KILL_GRACE,
            metrics=dict(addr="127.0.0.1", port=free_port(), linger=0),
            jobs=jobs,
        )
        retval.update(kwargs)
        return retval

    def metric(self, name: str, **labels) -> float:
        value = REGISTRY.get_sample_value(name, dict(instance_id=self.instance_id, **labels))
        return 0 if value is None else value

    def lock_file(self, name: str = "l1") -> str:
        try:
            with open(self.path(name)) as fh:
                return fh.read()
        except FileNotFoundError:
            return ""


class JobTest(SyncDirectorTestBase):
    """Jobs and ticks run in the test process, without the lifecycle."""

    def make(self, jobs: List[Dict[str, Any]], dry_run: bool = False) -> SyncDirector:
        env = EnvSettings(config_path="unused", dry_run=dry_run, run_once=True, log_level="INFO")
        sd = SyncDirector(
            structlog.get_logger("syncdirector-test"),
            env,
            config.validate_config(self.app_config(jobs)),
        )
        self.addCleanup(self.kill_action, sd)
        return sd

    def kill_action(self, sd: SyncDirector) -> None:
        proc = sd.action_runner.proc
        if proc is not None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def run_job(self, sd: SyncDirector, index: int = 0):
        with capture_logs() as logs:
            outcome = sd.run_job(sd.config.jobs[index])
        return outcome, logs

    def run_job_in_thread(self, sd: SyncDirector):
        holder: Dict[str, Any] = {}

        def target():
            holder["outcome"], holder["logs"] = self.run_job(sd)

        thread = threading.Thread(target=target)
        thread.start()
        self.assertTrue(wait_for(lambda: sd.action_runner.proc is not None))
        return thread, holder

    def token(self, logs) -> str:
        return [e for e in logs if e.get("event") == "job start"][0]["token"]

    def jobs_total(self, job_id: str, outcome: JobOutcome) -> float:
        return self.metric("syncdirector_jobs_total", job_id=job_id, outcome=outcome.value)

    def locks_left(self, job_id: str, reason: str, name: str = "l1") -> float:
        sd_host = config.validate_config(self.app_config([self.job("x", ["true"])])).local_host
        return self.metric(
            "syncdirector_locks_left_total",
            job_id=job_id,
            lock_host=sd_host,
            lock_path=self.path(name),
            reason=reason,
        )

    # Cases --------------------------------------------------------------------

    def test_succeeded_releases_locks(self):
        sd = self.make([self.job("j1", [f"touch {self.path('m1')}", f"touch {self.path('m2')}"])])
        outcome, logs = self.run_job(sd)
        self.assertEqual(JobOutcome.SUCCEEDED, outcome)
        self.assertTrue(os.path.exists(self.path("m1")) and os.path.exists(self.path("m2")))
        self.assertEqual("", self.lock_file())
        self.assertEqual(1, self.jobs_total("j1", JobOutcome.SUCCEEDED))
        end = [e for e in logs if e.get("event") == "job end"][0]
        self.assertEqual(self.token(logs), end["token"])

    def test_failed_action_aborts_job(self):
        sd = self.make([self.job("j1", ["exit 3", f"touch {self.path('m2')}"])])
        outcome, _ = self.run_job(sd)
        self.assertEqual(JobOutcome.ACTION_FAILED, outcome)
        self.assertFalse(os.path.exists(self.path("m2")))
        self.assertEqual("", self.lock_file())

    def test_processes_left_after_exit(self):
        sd = self.make([self.job("j1", ["sleep 600 & exit 0", f"touch {self.path('m2')}"])])
        outcome, logs = self.run_job(sd)
        self.assertEqual(JobOutcome.ACTION_FAILED, outcome)
        self.assertFalse(os.path.exists(self.path("m2")))
        self.assertEqual("", self.lock_file())
        events = [e["event"] for e in logs]
        # The group is empty before the first release attempt.
        pgid = [e for e in logs if e.get("event") == "action start"][0]["pgid"]
        self.assertFalse(group_alive(pgid))
        self.assertLess(
            events.index("action exited and left processes in its group"),
            events.index("lock released"),
        )

    def test_lock_timeout(self):
        held = LockFileContents(
            token="other",
            instance_id="other",
            job_id="j1",
            hostname="other",
            pid=1,
            acquired_at="2026-01-01T00:00:00+00:00",
            mode="run",
        ).render()
        with open(self.path("l1"), "w") as fh:
            fh.write(held)
        sd = self.make(
            [self.job("j1", [f"touch {self.path('m1')}"], [self.lock(acquire_timeout=1)])]
        )
        outcome, _ = self.run_job(sd)
        self.assertEqual(JobOutcome.LOCK_TIMEOUT, outcome)
        self.assertFalse(os.path.exists(self.path("m1")))
        self.assertEqual(held, self.lock_file())

    def test_unknown_outcome_leaves_locks(self):
        sd = self.make([self.job("j1", ["sleep 600"])])
        with (
            mock.patch.object(actions, "KILL_WAIT", 0),
            mock.patch.object(actions, "group_alive", return_value=True),
        ):
            sd.action_runner.kill_grace = 0
            thread, holder = self.run_job_in_thread(sd)
            sd.shutdown.set()
            thread.join(timeout=10)
        self.assertEqual(JobOutcome.LOCK_LEFT, holder["outcome"])
        self.assertIn(f"token={self.token(holder['logs'])}\n", self.lock_file())
        self.assertEqual(1, self.locks_left("j1", "unknown_outcome"))
        self.assertEqual(1, self.jobs_total("j1", JobOutcome.LOCK_LEFT))

    def test_exception_after_start(self):
        def raising_wait(real_wait):
            calls = {"n": 0}

            def wait(timeout=None):
                calls["n"] += 1
                if calls["n"] == 1:
                    raise RuntimeError("injected")
                return real_wait(timeout)

            return wait

        with self.subTest(msg="the kill empties the group"):
            sd = self.make([self.job("j1", ["sleep 600"])])
            with mock.patch.object(sd.shutdown, "wait", side_effect=raising_wait(sd.shutdown.wait)):
                outcome, _ = self.run_job(sd)
            # The action is known to have stopped, so the job is a bug, and its locks are released.
            self.assertEqual(JobOutcome.EXCEPTION, outcome)
            self.assertEqual("", self.lock_file())

        with self.subTest(msg="the group never empties"):
            sd = self.make([self.job("j2", ["sleep 600"])])
            with (
                mock.patch.object(sd.shutdown, "wait", side_effect=raising_wait(sd.shutdown.wait)),
                mock.patch.object(actions, "KILL_WAIT", 0),
                mock.patch.object(actions, "group_alive", return_value=True),
            ):
                sd.action_runner.kill_grace = 0
                outcome, logs = self.run_job(sd)
            self.assertEqual(JobOutcome.LOCK_LEFT, outcome)
            self.assertIn(f"token={self.token(logs)}\n", self.lock_file())
            self.assertEqual(1, self.locks_left("j2", "unknown_outcome"))

    def test_exception_outside_a_lock_attempt_and_an_action(self):
        sd = self.make([self.job("j1", [f"touch {self.path('m1')}"])])
        with mock.patch.object(sd, "run_actions", side_effect=RuntimeError("injected")):
            outcome, logs = self.run_job(sd)
        self.assertEqual(JobOutcome.EXCEPTION, outcome)
        self.assertFalse(os.path.exists(self.path("m1")))
        self.assertEqual("", self.lock_file())
        self.assertEqual(1, self.jobs_total("j1", JobOutcome.EXCEPTION))
        logged = [e for e in logs if e.get("event") == "exception in job"]
        self.assertTrue(logged[0].get("exc_info"))
        self.assertIn("job end", [e["event"] for e in logs])

    def test_signal_before_start_up_finished(self):
        # run() registers the handlers in this process, the main thread.
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            self.addCleanup(signal.signal, sig, signal.getsignal(sig))
        sd = self.make([self.job("j1", [f"touch {self.path('m1')}"])])
        real_take_pid_file = sd.take_pid_file

        def take_pid_file():
            taken = real_take_pid_file()
            self.addCleanup(os.close, sd.pid_fd)
            os.kill(os.getpid(), signal.SIGTERM)
            return taken

        with (
            capture_logs() as logs,
            mock.patch.object(sd, "take_pid_file", side_effect=take_pid_file),
            mock.patch.object(sd, "start_metrics") as start_metrics,
        ):
            self.assertEqual(0, sd.run())
        start_metrics.assert_not_called()
        self.assertIsNone(sd.scheduler)
        self.assertIn(
            "shutdown requested before start-up finished; nothing to stop",
            [e["event"] for e in logs],
        )

    def test_shutdown_between_actions(self):
        sd = self.make([self.job("j1", [f"touch {self.path('m1')}", f"touch {self.path('m2')}"])])
        real_run = sd.action_runner.run

        def run(*args, **kwargs):
            result = real_run(*args, **kwargs)
            sd.shutdown.set()
            return result

        with mock.patch.object(sd.action_runner, "run", side_effect=run):
            outcome, _ = self.run_job(sd)
        self.assertEqual(JobOutcome.SHUTDOWN, outcome)
        self.assertTrue(os.path.exists(self.path("m1")))
        self.assertFalse(os.path.exists(self.path("m2")))
        self.assertEqual("", self.lock_file())

    def test_dry_run(self):
        sd = self.make([self.job("j1", [f"touch {self.path('m1')}"])], dry_run=True)
        real_run = sd.action_runner.run
        seen: List[str] = []

        def run(*args, **kwargs):
            seen.append(self.lock_file())
            return real_run(*args, **kwargs)

        with mock.patch.object(sd.action_runner, "run", side_effect=run):
            outcome, logs = self.run_job(sd)
        self.assertEqual(JobOutcome.SUCCEEDED, outcome)
        self.assertFalse(os.path.exists(self.path("m1")))
        self.assertIn("mode=dry-run", seen[0].splitlines())
        self.assertEqual("", self.lock_file())
        logged = [e for e in logs if e.get("event") == "dry-run; not running the action's command"]
        self.assertEqual(f"touch {self.path('m1')}", logged[0]["command"])
        output = [e["event"] for e in logs if e.get("component") == "stdout"]
        self.assertTrue(
            wait_for(
                lambda: bool(output) or bool([e for e in logs if e.get("component") == "stdout"])
            )
        )
        output = [e["event"] for e in logs if e.get("component") == "stdout"]
        self.assertEqual(["syncdirector dry-run j1/a1"], output)

    def test_tick_runs_every_job(self):
        sd = self.make(
            [
                self.job("j1", ["exit 1"]),
                self.job("j2", [f"touch {self.path('m2')}"], [self.lock("l2")]),
            ]
        )
        with capture_logs():
            sd.tick()
        self.assertEqual([JobOutcome.ACTION_FAILED, JobOutcome.SUCCEEDED], sd.outcomes)
        self.assertTrue(os.path.exists(self.path("m2")))
        self.assertEqual(1, sd.run_once_exit_code())

    def test_run_once_exit_code(self):
        sd = self.make([self.job("j1", ["true"]), self.job("j2", ["true"], [self.lock("l2")])])
        self.assertEqual(1, sd.run_once_exit_code(), "the tick did not run")
        sd.outcomes = [JobOutcome.SUCCEEDED, JobOutcome.SUCCEEDED]
        self.assertEqual(0, sd.run_once_exit_code())
        sd.outcomes = [JobOutcome.SUCCEEDED, JobOutcome.LOCK_TIMEOUT]
        self.assertEqual(1, sd.run_once_exit_code())

    def test_tick_in_progress_is_skipped(self):
        sd = self.make([self.job("j1", [f"touch {self.path('m1')}"])])
        before = self.metric("syncdirector_ticks_skipped_total", reason="in_progress")
        sd.tick_lock.acquire()
        with capture_logs():
            sd.tick()
        sd.tick_lock.release()
        self.assertFalse(os.path.exists(self.path("m1")))
        after = self.metric("syncdirector_ticks_skipped_total", reason="in_progress")
        self.assertEqual(before + 1, after)

    def test_missed_tick_is_skipped(self):
        sd = self.make([self.job("j1", ["true"])])
        before = self.metric("syncdirector_ticks_skipped_total", reason="missed")
        with capture_logs() as logs:
            sd.on_missed(None)
        self.assertIn("tick skipped: missed", [e["event"] for e in logs])
        after = self.metric("syncdirector_ticks_skipped_total", reason="missed")
        self.assertEqual(before + 1, after)

    def test_sighup_during_linger_is_logged(self):
        sd = self.make([self.job("j1", ["true"])])

        def sighup(_seconds):
            sd.handle_sighup(signal.SIGHUP, None)

        with capture_logs() as logs, mock.patch.object(time, "sleep", side_effect=sighup):
            sd.linger()
        self.assertIn("SIGHUP ignored during shutdown", [e["event"] for e in logs])

    def test_second_signal_after_action_ended(self):
        sd = self.make([self.job("j1", ["true"])])
        self.run_job(sd)
        sd.shutdown.set()
        with mock.patch.object(os, "killpg") as killpg, mock.patch.object(os, "_exit") as exit_:
            sd.handle_shutdown_signal(signal.SIGTERM, None)
        exit_.assert_called_once_with(1)
        killpg.assert_not_called()

    def test_shutdown_cap(self):
        sd = self.make(
            [self.job("j1", ["true"], [self.lock("l1"), self.lock("l2"), self.lock("l3")])]
        )
        job_locks = JobLocks(
            logger=sd.logger,
            config=sd.config,
            job=sd.config.jobs[0],
            token="T1",
            mode="run",
            shutdown=sd.shutdown,
            runner_for=sd.runner_for,
        )
        l1, l2, l3 = job_locks.states
        l1.acquired = True
        l2.acquired = True
        l2.in_progress = Operation.RELEASE
        l3.in_progress = Operation.ACQUIRE
        sd.job_locks = job_locks
        with capture_logs() as logs, mock.patch.object(os, "_exit", side_effect=ExitCalled):
            with self.assertRaises(ExitCalled):
                sd.shutdown_cap()
        left = {e["lock_path"]: e["event"] for e in logs if e.get("log_level") == "error"}
        self.assertEqual(
            {
                self.path("l1"): "shutdown_timeout reached; lock not released, left for a person",
                self.path("l2"): "shutdown_timeout reached; lock release in progress, left for a person",
                self.path("l3"): "shutdown_timeout reached; lock acquire in progress, left for a person",
            },
            left,
        )
        for name in ("l1", "l2", "l3"):
            self.assertEqual(1, self.locks_left("j1", "shutdown_timeout", name))

    def test_pid_file(self):
        first = self.make([self.job("j1", ["true"])])
        second = self.make([self.job("j1", ["true"])])
        with capture_logs():
            self.assertTrue(first.take_pid_file())
            self.addCleanup(os.close, first.pid_fd)
            with open(self.pid_file) as fh:
                contents = fh.read()
            self.assertEqual(f"{os.getpid()}\n", contents)
            self.assertFalse(second.take_pid_file())
        with open(self.pid_file) as fh:
            self.assertEqual(contents, fh.read())

    def test_pid_file_left_by_a_dead_instance(self):
        with open(self.pid_file, "w") as fh:
            # A live process that is not an instance.
            fh.write("1\n")
        sd = self.make([self.job("j1", ["true"])])
        with capture_logs():
            self.assertTrue(sd.take_pid_file())
        self.addCleanup(os.close, sd.pid_fd)
        with open(self.pid_file) as fh:
            self.assertEqual(f"{os.getpid()}\n", fh.read())

    def test_pid_file_not_a_regular_file(self):
        os.mkfifo(self.pid_file)
        sd = self.make([self.job("j1", ["true"])])
        with capture_logs() as logs:
            self.assertFalse(sd.take_pid_file())
        self.assertIn("pid file is not a regular file", [e["event"] for e in logs])

    def test_pid_file_is_a_symlink(self):
        target = os.path.join(self.pid_dir, "target")
        with open(target, "w") as fh:
            fh.write("unchanged\n")
        os.symlink(target, self.pid_file)
        sd = self.make([self.job("j1", ["true"])])
        with capture_logs() as logs:
            self.assertFalse(sd.take_pid_file())
        self.assertIn("cannot open pid file", [e["event"] for e in logs])
        with open(target) as fh:
            self.assertEqual("unchanged\n", fh.read())


class LifecycleTest(SyncDirectorTestBase):
    """Each instance runs as a separate OS process, to receive real signals."""

    def start(
        self,
        jobs,
        run_once: bool = True,
        dry_run: bool = False,
        extra_env: Optional[Dict[str, str]] = None,
        **kwargs,
    ) -> InstanceProcess:
        config_path = write_config(self.path("config.yaml"), self.app_config(jobs, **kwargs))
        instance = InstanceProcess(
            config_path,
            self.path(f"instance-{uuid.uuid4().hex[:8]}.log"),
            run_once=run_once,
            dry_run=dry_run,
            extra_env=extra_env,
        )
        self.addCleanup(instance.kill)
        return instance

    def track_group(self, pgid: int) -> None:
        def kill():
            try:
                os.killpg(pgid, signal.SIGKILL)
            except ProcessLookupError:
                pass

        self.addCleanup(kill)

    def scrape(self, port: int, name: str, **labels) -> float:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=5) as response:
            body = response.read().decode()
        want = dict(instance_id=self.instance_id, **labels)
        for family in text_string_to_metric_families(body):
            for sample in family.samples:
                if sample.name == name and sample.labels == want:
                    return sample.value
        return 0

    def action_pgid(self, instance: InstanceProcess) -> int:
        pgid = instance.wait_for_log("action start")["pgid"]
        self.track_group(pgid)
        return pgid

    # Cases --------------------------------------------------------------------

    def test_run_once(self):
        instance = self.start([self.job("j1", [f"touch {self.path('m1')}"])])
        self.assertEqual(0, instance.wait(PROCESS_TIMEOUT))
        self.assertTrue(os.path.exists(self.path("m1")))
        self.assertEqual("", self.lock_file())
        self.assertEqual("succeeded", instance.messages("job end")[0]["outcome"])

    def test_run_once_exits_1_on_failure(self):
        instance = self.start([self.job("j1", ["exit 1"])])
        self.assertEqual(1, instance.wait(PROCESS_TIMEOUT))

    def test_invalid_env_vars(self):
        for name, extra_env in (
            ("a value that is not 0 or 1", {config.DRYRUN_ENV_VAR_KEY: "true"}),
            ("an unknown name", {f"{config.ENV_VAR_PREFIX}_DRY_RUN": "1"}),
        ):
            with self.subTest(msg=name):
                marker = self.path(f"m-{uuid.uuid4().hex[:8]}")
                instance = self.start([self.job("j1", [f"touch {marker}"])], extra_env=extra_env)
                self.assertNotEqual(0, instance.wait(PROCESS_TIMEOUT))
                self.assertEqual(1, len(instance.messages("invalid env vars")))
                self.assertEqual([], instance.messages("job start"))
                self.assertFalse(os.path.exists(marker))

    def test_shutdown_during_a_lock_wait_releases_earlier_locks(self):
        held = LockFileContents(
            token="other",
            instance_id="other",
            job_id="j1",
            hostname="other",
            pid=1,
            acquired_at="2026-01-01T00:00:00+00:00",
            mode="run",
        ).render()
        with open(self.path("l2"), "w") as fh:
            fh.write(held + "\n")
        # Lock key order acquires l1 before waiting on l2.
        instance = self.start(
            [
                self.job(
                    "j1",
                    [f"touch {self.path('m1')}"],
                    [self.lock("l2", acquire_timeout=600), self.lock("l1")],
                )
            ]
        )
        instance.wait_for_log("waiting for lock", lock_path=self.path("l2"))
        self.assertIn("token=", self.lock_file("l1"))
        instance.signal(signal.SIGTERM)
        self.assertEqual(1, instance.wait(PROCESS_TIMEOUT))
        self.assertEqual("shutdown", instance.messages("job end")[0]["outcome"])
        self.assertEqual("", self.lock_file("l1"))
        self.assertEqual(held + "\n", self.lock_file("l2"))
        self.assertFalse(os.path.exists(self.path("m1")))

    def test_kill_on_shutdown_with_children(self):
        instance = self.start([self.job("j1", ["sh -c 'sleep 600 & sleep 600'"])])
        pgid = self.action_pgid(instance)
        instance.signal(signal.SIGTERM)
        self.assertEqual(1, instance.wait(PROCESS_TIMEOUT))
        self.assertFalse(group_alive(pgid))
        self.assertEqual("", self.lock_file())
        self.assertEqual("shutdown", instance.messages("job end")[0]["outcome"])

    def test_child_outlives_the_leader(self):
        done = self.path("child-done")
        instance = self.start(
            [
                self.job(
                    "j1",
                    [
                        f"sh -c 'trap \"sleep 1; touch {done}; exit 0\" TERM; sleep 600 & wait' & wait"
                    ],
                )
            ]
        )
        self.action_pgid(instance)
        time.sleep(0.5)
        instance.signal(signal.SIGTERM)
        self.assertTrue(wait_for(lambda: self.lock_file() == "", timeout=PROCESS_TIMEOUT))
        # The lock was released only once the child was gone.
        self.assertTrue(os.path.exists(done))
        self.assertEqual(1, instance.wait(PROCESS_TIMEOUT))

    def test_second_signal(self):
        instance = self.start([self.job("j1", ["trap '' TERM; sleep 600"])], kill_grace=10)
        pgid = self.action_pgid(instance)
        instance.signal(signal.SIGTERM)
        instance.wait_for_log("killing action on shutdown")
        start = time.monotonic()
        instance.signal(signal.SIGTERM)
        self.assertEqual(1, instance.wait(PROCESS_TIMEOUT))
        self.assertLess(time.monotonic() - start, KILL_GRACE)
        self.assertTrue(wait_for(lambda: not group_alive(pgid), timeout=5))
        # Locks are left for a person.
        self.assertIn("token=", self.lock_file())

    def test_sighup_while_idle(self):
        instance = self.start([self.job("j1", ["sleep 1"])], run_once=False)
        instance.wait_for_log("scheduler started")
        instance.signal(signal.SIGHUP)
        instance.signal(signal.SIGHUP)
        instance.wait_for_log("job end")
        time.sleep(1)
        self.assertEqual(1, len(instance.messages("job start")))
        instance.signal(signal.SIGTERM)
        self.assertEqual(0, instance.wait(PROCESS_TIMEOUT))

    def test_sighup_during_a_tick(self):
        instance = self.start([self.job("j1", ["sleep 2"])], run_once=False)
        instance.wait_for_log("scheduler started")
        instance.signal(signal.SIGHUP)
        self.action_pgid(instance)
        instance.signal(signal.SIGHUP)
        instance.wait_for_log("tick skipped: another tick is in progress")
        instance.wait_for_log("job end")
        self.assertEqual(1, len(instance.messages("job start")))
        instance.signal(signal.SIGTERM)
        self.assertEqual(0, instance.wait(PROCESS_TIMEOUT))

    def test_sighup_during_shutdown(self):
        instance = self.start([self.job("j1", ["trap '' TERM; sleep 600"])], run_once=False)
        instance.wait_for_log("scheduler started")
        instance.signal(signal.SIGHUP)
        self.action_pgid(instance)
        instance.signal(signal.SIGTERM)
        instance.wait_for_log("killing action on shutdown")
        instance.signal(signal.SIGHUP)
        self.assertEqual(0, instance.wait(PROCESS_TIMEOUT))
        self.assertEqual(1, len(instance.messages("SIGHUP ignored during shutdown")))
        self.assertEqual(1, len(instance.messages("job start")))

    def test_sighup_in_run_once(self):
        instance = self.start([self.job("j1", ["sleep 2"])])
        self.action_pgid(instance)
        instance.signal(signal.SIGHUP)
        self.assertEqual(0, instance.wait(PROCESS_TIMEOUT))
        self.assertEqual(1, len(instance.messages("SIGHUP ignored in run-once mode")))
        self.assertEqual(1, len(instance.messages("job start")))

    def test_dry_run_refuses_to_start_while_the_instance_runs(self):
        with open(self.pid_file, "w") as fh:
            fh.write("647\n")
        fd = os.open(self.pid_file, os.O_RDWR)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        instance = self.start([self.job("j1", [f"touch {self.path('m1')}"])], dry_run=True)
        self.assertEqual(1, instance.wait(PROCESS_TIMEOUT))
        instance.wait_for_log("another instance with this instance_id is running")
        with open(self.pid_file) as fh:
            self.assertEqual("647\n", fh.read())
        self.assertEqual([], instance.messages("job start"))

    def test_overlapping_cron_ticks(self):
        # The shortest cron schedule is a minute, so this test takes up to two.
        port = free_port()
        instance = self.start(
            [self.job("j1", ["sleep 600"])],
            run_once=False,
            cron_schedule="* * * * *",
            metrics=dict(addr="127.0.0.1", port=port, linger=0),
        )
        self.track_group(instance.wait_for_log("action start", timeout=65)["pgid"])
        instance.wait_for_log("tick skipped: the previous tick is still running", timeout=65)
        # The listener logs before it increments the counter.
        deadline = time.monotonic() + 5
        while self.scrape(port, "syncdirector_ticks_skipped_total", reason="in_progress") < 1:
            self.assertLess(time.monotonic(), deadline, "ticks_skipped_total not incremented")
            time.sleep(0.1)
        instance.signal(signal.SIGTERM)
        self.assertEqual(0, instance.wait(PROCESS_TIMEOUT))
