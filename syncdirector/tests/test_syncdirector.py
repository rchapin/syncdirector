# This software is released under the Revised BSD License.
# See LICENSE for details
#
# Copyright (c) 2019-2026, Ryan Chapin, https://www.ryanchapin.com
# All rights reserved.

import os
import signal
import threading
from typing import Any, Dict, List
from unittest import mock

import structlog
from prometheus_client import REGISTRY
from structlog.testing import capture_logs

from syncdirector.lib import actions, config
from syncdirector.lib.config import EnvSettings
from syncdirector.lib.enums import JobOutcome
from syncdirector.lib.syncdirector import SyncDirector
from syncdirector.tests.instance_process import wait_timeout
from syncdirector.tests.syncdirector_test_base import LOCAL_HOST, SyncDirectorTestBase, wait_for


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

    def metric(self, name: str, **labels) -> float:
        value = REGISTRY.get_sample_value(name, dict(instance_id=self.instance_id, **labels))
        return 0 if value is None else value

    def jobs_total(self, job_id: str, outcome: JobOutcome) -> float:
        return self.metric("syncdirector_jobs_total", job_id=job_id, outcome=outcome.value)

    def locks_left(self, job_id: str, reason: str, name: str = "l1") -> float:
        return self.metric(
            "syncdirector_locks_left_total",
            job_id=job_id,
            lock_host=LOCAL_HOST,
            lock_path=self.path(name),
            reason=reason,
        )

    # Cases --------------------------------------------------------------------

    def test_unknown_outcome_leaves_locks(self):
        sd = self.make([self.job("j1", ["sleep 600"])])
        with (
            mock.patch.object(actions, "KILL_WAIT", 0),
            mock.patch.object(actions, "group_alive", return_value=True),
        ):
            sd.action_runner.kill_grace = 0
            thread, holder = self.run_job_in_thread(sd)
            sd.shutdown.set()
            thread.join(timeout=wait_timeout(10))
        self.assertEqual(JobOutcome.LOCK_LEFT, holder["outcome"])
        self.assertIn(f"token={self.token(holder['logs'])}\n", self.lock_file())
        self.assertEqual(1, self.locks_left("j1", "unknown_outcome"))
        self.assertEqual(1, self.jobs_total("j1", JobOutcome.LOCK_LEFT))
        # The group may still have members, so it stays recorded for the second signal.
        self.assertIsNotNone(sd.action_runner.proc)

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

    def test_run_once_exit_code(self):
        sd = self.make([self.job("j1", ["true"]), self.job("j2", ["true"], [self.lock("l2")])])
        self.assertEqual(1, sd.run_once_exit_code(), "the tick did not run")
        sd.outcomes = [JobOutcome.SUCCEEDED, JobOutcome.SUCCEEDED]
        self.assertEqual(0, sd.run_once_exit_code())
        sd.outcomes = [JobOutcome.SUCCEEDED, JobOutcome.LOCK_TIMEOUT]
        self.assertEqual(1, sd.run_once_exit_code())
