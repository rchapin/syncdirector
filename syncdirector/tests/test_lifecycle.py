# This software is released under the Revised BSD License.
# See LICENSE for details
#
# Copyright (c) 2019-2026, Ryan Chapin, https://www.ryanchapin.com
# All rights reserved.

import fcntl
import os
import shutil
import signal
import subprocess
import time
import urllib.request
import uuid
from typing import Dict, Optional

from prometheus_client.parser import text_string_to_metric_families

from syncdirector.lib import actions, config
from syncdirector.lib.actions import group_alive
from syncdirector.tests.instance_process import (
    InstanceProcess,
    free_port,
    wait_timeout,
    write_config,
)
from syncdirector.tests.syncdirector_test_base import (
    KILL_GRACE,
    PROCESS_TIMEOUT,
    SyncDirectorTestBase,
    wait_for,
)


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

    def scrape(self, port: int, name: str, **labels) -> Optional[float]:
        url = f"http://127.0.0.1:{port}/metrics"
        with urllib.request.urlopen(url, timeout=wait_timeout(5)) as response:
            body = response.read().decode()
        want = dict(instance_id=self.instance_id, **labels)
        for family in text_string_to_metric_families(body):
            for sample in family.samples:
                if sample.name == name and sample.labels == want:
                    return sample.value
        return None

    def action_pgid(self, instance: InstanceProcess) -> int:
        pgid = instance.wait_for_log("action start")["pgid"]
        self.track_group(pgid)
        return pgid

    def hold_mutex(self, name: str) -> subprocess.Popen:
        """Holds the lock's mutex until the returned process is killed."""
        mutex = f"{self.path(name)}.mutex"
        # -o, so that the lock is held by flock alone and is released when it is killed.
        holder = subprocess.Popen(
            ["flock", "-o", mutex, "sleep", "600"],
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.addCleanup(holder.wait)
        # Killing flock alone would leave its sleep running.
        self.track_group(holder.pid)
        while subprocess.run(["flock", "-n", mutex, "true"]).returncode == 0:
            time.sleep(0.02)
        return holder

    def outcomes(self, instance: InstanceProcess):
        return [e["outcome"] for e in instance.messages("job end")]

    def is_alive(self, pid: int) -> bool:
        try:
            with open(f"/proc/{pid}/stat") as fh:
                return fh.read().split()[2] != "Z"
        except FileNotFoundError:
            return False

    # Cases --------------------------------------------------------------------

    def test_run_once(self):
        instance = self.start(
            [self.job("j1", [f"touch {self.path('m1')}", f"touch {self.path('m2')}"])]
        )
        self.assertEqual(0, instance.wait(PROCESS_TIMEOUT))
        self.assertTrue(os.path.exists(self.path("m1")))
        self.assertTrue(os.path.exists(self.path("m2")))
        self.assertEqual("", self.lock_file())
        self.assertEqual(["succeeded"], self.outcomes(instance))

    def test_run_once_exits_1_on_failure(self):
        instance = self.start([self.job("j1", ["exit 3", f"touch {self.path('m2')}"])])
        self.assertEqual(1, instance.wait(PROCESS_TIMEOUT))
        self.assertFalse(os.path.exists(self.path("m2")))
        self.assertEqual("", self.lock_file())
        self.assertEqual(["action_failed"], self.outcomes(instance))

    def test_tick_runs_every_job(self):
        instance = self.start(
            [
                self.job("j1", ["exit 1"]),
                self.job("j2", [f"touch {self.path('m2')}"], [self.lock("l2")]),
            ]
        )
        self.assertEqual(1, instance.wait(PROCESS_TIMEOUT))
        self.assertTrue(os.path.exists(self.path("m2")))
        self.assertEqual(["action_failed", "succeeded"], self.outcomes(instance))

    def test_processes_left_after_exit(self):
        pid_file = self.path("child.pid")
        instance = self.start(
            [
                self.job(
                    "j1", [f"sleep 600 & echo $! > {pid_file}; exit 0", f"touch {self.path('m2')}"]
                )
            ]
        )
        self.action_pgid(instance)
        self.assertEqual(1, instance.wait(PROCESS_TIMEOUT))
        self.assertEqual(["action_failed"], self.outcomes(instance))
        self.assertFalse(os.path.exists(self.path("m2")))
        self.assertEqual("", self.lock_file())
        with open(pid_file) as fh:
            self.assertFalse(self.is_alive(int(fh.read())))

    def test_process_that_leaves_the_group_and_holds_stdout(self):
        pid_file = self.path("setsid.pid")

        def kill():
            try:
                with open(pid_file) as fh:
                    os.kill(int(fh.read()), signal.SIGKILL)
            except (FileNotFoundError, ValueError, ProcessLookupError):
                pass

        self.addCleanup(kill)
        # The child writes its pid only after setsid has taken it out of the group.
        instance = self.start(
            [
                self.job(
                    "j1",
                    [
                        f"setsid sh -c 'echo $$ > {pid_file}; exec sleep 600' & "
                        f"while [ ! -s {pid_file} ]; do sleep 0.01; done"
                    ],
                )
            ]
        )
        self.assertEqual(0, instance.wait(PROCESS_TIMEOUT))
        self.assertEqual(["succeeded"], self.outcomes(instance))

    def test_output_from_both_streams_is_logged(self):
        instance = self.start(
            [self.job("j1", ["echo out; echo '  err' >&2"])],
            # So that the stream readers, daemon threads, log the last lines before the exit.
            metrics=dict(addr="127.0.0.1", port=free_port(), linger=1),
        )
        self.assertEqual(0, instance.wait(PROCESS_TIMEOUT))
        lines = {(e["component"], e["message"]) for e in instance.logs() if e.get("component")}
        self.assertEqual({("stdout", "out"), ("stderr", "  err")}, lines)

    def test_invalid_utf8_and_lots_of_output(self):
        instance = self.start(
            [self.job("j1", [r"printf '\377\n'; head -c 200000 /dev/zero | tr '\0' x; exit 4"])],
            # So that the stream readers, daemon threads, log the last lines before the exit.
            metrics=dict(addr="127.0.0.1", port=free_port(), linger=1),
        )
        self.assertEqual(1, instance.wait(PROCESS_TIMEOUT))
        events = [e["message"] for e in instance.logs() if e.get("component") == "stdout"]
        self.assertEqual("�", events[0])
        self.assertEqual(200000, sum(len(e) for e in events[1:]))

    def test_dry_run(self):
        instance = self.start([self.job("j1", [f"touch {self.path('m1')}"])], dry_run=True)
        self.assertEqual(0, instance.wait(PROCESS_TIMEOUT))
        self.assertFalse(os.path.exists(self.path("m1")))
        self.assertEqual("", self.lock_file())

    def test_dry_run_holds_real_locks(self):
        self.hold_lock("l2")
        # Lock key order acquires l1 before waiting on l2, which keeps l1 held while it is read.
        instance = self.start(
            [self.job("j1", [f"touch {self.path('m1')}"], [self.lock("l1"), self.lock("l2")])],
            dry_run=True,
        )
        instance.wait_for_log("waiting for lock", last_result="HELD")
        lines = self.lock_file("l1").splitlines()
        self.assertIn(f"pid={instance.pid}", lines)
        self.assertIn("mode=dry-run", lines)
        os.remove(self.path("l2"))
        self.assertEqual(0, instance.wait(PROCESS_TIMEOUT))
        self.assertFalse(os.path.exists(self.path("m1")))
        self.assertEqual("", self.lock_file("l1"))
        self.assertEqual("", self.lock_file("l2"))

    def test_action_running_since(self):
        port = free_port()
        gauge = "syncdirector_action_running_since_seconds"
        before = time.time()
        instance = self.start(
            [self.job("j1", ["sleep 600"])], metrics=dict(addr="127.0.0.1", port=port, linger=5)
        )
        self.action_pgid(instance)
        running_since = self.scrape(port, gauge, job_id="j1", action_id="a1")
        self.assertIsNotNone(running_since)
        self.assertLessEqual(before, running_since)
        self.assertLessEqual(running_since, time.time())
        instance.signal(signal.SIGTERM)
        instance.wait_for_log("metrics server lingering")
        self.assertIsNone(self.scrape(port, gauge, job_id="j1", action_id="a1"))
        instance.wait(PROCESS_TIMEOUT)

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

    # Pid file -----------------------------------------------------------------

    def test_does_not_start_while_the_pid_file_is_locked(self):
        with open(self.pid_file, "w") as fh:
            fh.write("1\n")
        fd = os.open(self.pid_file, os.O_RDWR)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        instance = self.start([self.job("j1", [f"touch {self.path('m1')}"])])
        self.assertEqual(1, instance.wait(PROCESS_TIMEOUT))
        with open(self.pid_file) as fh:
            self.assertEqual("1\n", fh.read())
        self.assertEqual([], instance.messages("job start"))
        self.assertFalse(os.path.exists(self.path("m1")))

    def test_starts_with_a_pid_file_left_by_a_dead_instance(self):
        # A pid now used by a live process that is not an instance.
        with open(self.pid_file, "w") as fh:
            fh.write("1\n")
        instance = self.start([self.job("j1", [f"touch {self.path('m1')}"])])
        self.assertEqual(0, instance.wait(PROCESS_TIMEOUT))
        self.assertTrue(os.path.exists(self.path("m1")))

    def test_pid_file_not_a_regular_file(self):
        os.mkfifo(self.pid_file)
        instance = self.start([self.job("j1", [f"touch {self.path('m1')}"])])
        self.assertEqual(1, instance.wait(PROCESS_TIMEOUT))
        self.assertEqual([], instance.messages("job start"))
        self.assertFalse(os.path.exists(self.path("m1")))

    def test_pid_file_is_a_symlink(self):
        target = os.path.join(self.pid_dir, "target")
        with open(target, "w") as fh:
            fh.write("unchanged\n")
        os.symlink(target, self.pid_file)
        instance = self.start([self.job("j1", [f"touch {self.path('m1')}"])])
        self.assertEqual(1, instance.wait(PROCESS_TIMEOUT))
        with open(target) as fh:
            self.assertEqual("unchanged\n", fh.read())
        self.assertEqual([], instance.messages("job start"))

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

    # Locks --------------------------------------------------------------------

    def test_held_lock_times_out(self):
        held = self.hold_lock("l2")
        # Lock key order acquires l1 before waiting on l2.
        instance = self.start(
            [
                self.job(
                    "j1",
                    [f"touch {self.path('m1')}"],
                    [self.lock("l1"), self.lock("l2", acquire_timeout=2)],
                )
            ]
        )
        self.assertEqual(1, instance.wait(PROCESS_TIMEOUT))
        self.assertEqual(["lock_timeout"], self.outcomes(instance))
        self.assertFalse(os.path.exists(self.path("m1")))
        self.assertEqual("", self.lock_file("l1"))
        self.assertEqual(held, self.lock_file("l2"))

    def test_busy_mutex_clears(self):
        holder = self.hold_mutex("l1")
        instance = self.start([self.job("j1", [f"touch {self.path('m1')}"])])
        instance.wait_for_log("lock mutex busy")
        holder.kill()
        self.assertEqual(0, instance.wait(PROCESS_TIMEOUT))
        self.assertTrue(os.path.exists(self.path("m1")))
        self.assertEqual("", self.lock_file())

    def test_error_write_after_mv(self):
        shim_dir = self.path("bin")
        os.mkdir(shim_dir)
        real_sync = shutil.which("sync")
        # Fails the sync of the lock file and its directory, after the mv.
        with open(os.path.join(shim_dir, "sync"), "w") as fh:
            fh.write(f'#!/bin/sh\n[ "$#" -ge 2 ] && exit 1\nexec {real_sync} "$@"\n')
        os.chmod(os.path.join(shim_dir, "sync"), 0o755)
        instance = self.start(
            [self.job("j1", [f"touch {self.path('m1')}"])],
            extra_env={"PATH": f"{shim_dir}:{os.environ['PATH']}"},
        )
        self.assertEqual(1, instance.wait(PROCESS_TIMEOUT))
        self.assertEqual(["acquire_error"], self.outcomes(instance))
        self.assertFalse(os.path.exists(self.path("m1")))
        token = instance.messages("job start")[0]["token"]
        self.assertIn(f"token={token}\n", self.lock_file())

    def test_shutdown_during_a_lock_wait_releases_earlier_locks(self):
        held = self.hold_lock("l2")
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
        self.assertEqual(["shutdown"], self.outcomes(instance))
        self.assertEqual("", self.lock_file("l1"))
        self.assertEqual(held, self.lock_file("l2"))
        self.assertFalse(os.path.exists(self.path("m1")))

    def test_release_busy_clears(self):
        instance = self.start([self.job("j1", ["sleep 3"])])
        self.action_pgid(instance)
        holder = self.hold_mutex("l1")
        instance.wait_for_log("retrying lock release", last_result="BUSY")
        holder.kill()
        self.assertEqual(0, instance.wait(PROCESS_TIMEOUT))
        self.assertEqual("", self.lock_file())

    def test_release_perm_gives_up_at_once(self):
        if os.geteuid() == 0:
            self.skipTest("root can write a mode 0444 file")
        # A release that retried would run until release_timeout, well past PROCESS_TIMEOUT.
        instance = self.start(
            [
                self.job(
                    "j1",
                    [f"chmod 444 {self.path('l1')}.mutex"],
                    [self.lock("l1", release_timeout=600)],
                )
            ]
        )
        self.assertEqual(1, instance.wait(PROCESS_TIMEOUT))
        self.assertEqual(["lock_left"], self.outcomes(instance))
        token = instance.messages("job start")[0]["token"]
        self.assertIn(f"token={token}\n", self.lock_file())

    def test_release_timeout(self):
        instance = self.start([self.job("j1", ["sleep 3"], [self.lock("l1", release_timeout=1)])])
        self.action_pgid(instance)
        self.hold_mutex("l1")
        self.assertEqual(1, instance.wait(PROCESS_TIMEOUT))
        self.assertEqual(["lock_left"], self.outcomes(instance))
        token = instance.messages("job start")[0]["token"]
        self.assertIn(f"token={token}\n", self.lock_file())

    # Shutdown -----------------------------------------------------------------

    def test_kill_on_shutdown_with_children(self):
        instance = self.start([self.job("j1", ["sh -c 'sleep 600 & sleep 600'"])])
        pgid = self.action_pgid(instance)
        instance.signal(signal.SIGTERM)
        self.assertEqual(1, instance.wait(PROCESS_TIMEOUT))
        self.assertFalse(group_alive(pgid))
        self.assertEqual("", self.lock_file())
        self.assertEqual(["shutdown"], self.outcomes(instance))

    def test_kill_escalates_to_sigkill(self):
        ready = self.path("ready")
        instance = self.start([self.job("j1", [f"trap '' TERM; touch {ready}; sleep 600"])])
        pgid = self.action_pgid(instance)
        self.assertTrue(wait_for(lambda: os.path.exists(ready)))
        start = time.monotonic()
        instance.signal(signal.SIGTERM)
        self.assertEqual(1, instance.wait(PROCESS_TIMEOUT))
        elapsed = time.monotonic() - start
        self.assertGreaterEqual(elapsed, KILL_GRACE)
        self.assertLess(elapsed, KILL_GRACE + actions.KILL_WAIT)
        self.assertFalse(group_alive(pgid))
        self.assertEqual("", self.lock_file())
        self.assertEqual(["shutdown"], self.outcomes(instance))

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

    # SIGHUP and ticks ---------------------------------------------------------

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
        port = free_port()
        instance = self.start(
            [self.job("j1", ["sleep 2"])],
            run_once=False,
            metrics=dict(addr="127.0.0.1", port=port, linger=0),
        )
        instance.wait_for_log("scheduler started")
        instance.signal(signal.SIGHUP)
        self.action_pgid(instance)
        instance.signal(signal.SIGHUP)
        instance.wait_for_log("tick skipped: another tick is in progress")
        # The tick logs before it increments the counter.
        name = "syncdirector_ticks_skipped_total"
        self.assertTrue(wait_for(lambda: self.scrape(port, name, reason="in_progress") == 1))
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

    def test_sighup_during_linger(self):
        instance = self.start(
            [self.job("j1", ["true"])],
            run_once=False,
            metrics=dict(addr="127.0.0.1", port=free_port(), linger=5),
        )
        instance.wait_for_log("scheduler started")
        instance.signal(signal.SIGTERM)
        instance.wait_for_log("metrics server lingering")
        instance.signal(signal.SIGHUP)
        self.assertEqual(0, instance.wait(PROCESS_TIMEOUT))
        self.assertEqual(1, len(instance.messages("SIGHUP ignored during shutdown")))
        self.assertEqual([], instance.messages("job start"))

    def test_sighup_in_run_once(self):
        instance = self.start([self.job("j1", ["sleep 2"])])
        self.action_pgid(instance)
        instance.signal(signal.SIGHUP)
        self.assertEqual(0, instance.wait(PROCESS_TIMEOUT))
        self.assertEqual(1, len(instance.messages("SIGHUP ignored in run-once mode")))
        self.assertEqual(1, len(instance.messages("job start")))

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
        name = "syncdirector_ticks_skipped_total"
        self.assertTrue(
            wait_for(lambda: (self.scrape(port, name, reason="in_progress") or 0) >= 1, timeout=5),
            "ticks_skipped_total not incremented",
        )
        instance.signal(signal.SIGTERM)
        self.assertEqual(0, instance.wait(PROCESS_TIMEOUT))
