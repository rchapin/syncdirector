# This software is released under the Revised BSD License.
# See LICENSE for details
#
# Copyright (c) 2019-2026, Ryan Chapin, https://www.ryanchapin.com
# All rights reserved.

import os
import signal
import stat
import subprocess
import time
import urllib.request
import uuid
from typing import Any, Dict, List

from syncdirector.integration_tests.int_test_utils import (
    INSTANCE_ID_DEFAULT,
    ContainerType,
    IntegrationTestUtils,
    action,
    job,
    lock,
)
from syncdirector.integration_tests.it_base import (
    DataLocation,
    ExpectedData,
    ExpectedDir,
    ExpectedFile,
    RemoteLockITBase,
)
from syncdirector.lib.lock_scripts import LockFileContents
from syncdirector.tests.instance_process import InstanceProcess, free_port, wait_timeout

# Long enough for a start-up, a job, and a shutdown.
PROCESS_TIMEOUT = wait_timeout(60)
SECOND_INSTANCE_ID = "test-instance-2"
REMOTE_HOST = "remote"
REMOTE_LOCK_PATH = "/var/tmp/l1"
REMOTE_LOCK_PATH_2 = "/var/tmp/l2"

TEST_SHELL_SCRIPT = """#!/bin/bash
df
ls -al /var/tmp/
"""


class ITSyncDirector(RemoteLockITBase):

    def setUp(self):
        super().setUp()
        self.ssh = IntegrationTestUtils.ssh_command(self.test_configs, self.home_dir)
        self.target = self.test_configs[ContainerType.TARGET.address_key]
        self.local_lock_path = os.path.join(self.test_configs["lock_dir"], "l1")

    # Helpers ------------------------------------------------------------------

    def hosts(self) -> Dict[str, Any]:
        return {REMOTE_HOST: IntegrationTestUtils.host_entry(self.test_configs, ContainerType.REMOTE)}

    def start(
        self,
        jobs: List[Dict[str, Any]],
        run_once: bool = True,
        dry_run: bool = False,
        instance_id: str = INSTANCE_ID_DEFAULT,
        **kwargs,
    ) -> InstanceProcess:
        app_config = IntegrationTestUtils.app_config(
            self.test_configs, jobs, hosts=self.hosts(), instance_id=instance_id, **kwargs
        )
        # One file per instance, so that instances running side by side keep their own config.
        name = f"{instance_id}-{uuid.uuid4().hex[:8]}"
        config_path = IntegrationTestUtils.write_app_config(
            self.test_configs, app_config, f"{name}.yaml"
        )
        log_path = os.path.join(self.test_configs["config_dir"], f"instance-{name}.log")
        instance = InstanceProcess(
            config_path, log_path, home_dir=self.home_dir, run_once=run_once, dry_run=dry_run
        )
        self.addCleanup(instance.kill)
        return instance

    def rsync_to_target(self, source: str) -> str:
        return f'rsync -av --delete -e "{self.ssh}" {source} root@{self.target}:/data'

    def rsync_local(self, source: str) -> str:
        return f"rsync -av --delete {source} {self.test_configs['test_local_sync_target_dir']}"

    def on_target(self, command: str) -> str:
        return f"{self.ssh} root@{self.target} {command}"

    def holder_contents(self) -> str:
        return LockFileContents(
            token="other-token",
            instance_id="other-instance",
            job_id="other-job",
            hostname="other-host",
            pid=647,
            acquired_at="2026-01-01T00:00:00+00:00",
            mode="run",
        ).render()

    def hold_local_lock(self, path: str) -> None:
        with open(path, "w") as fh:
            # A trailing newline, as acquire.sh writes, so that HELD is on a line of its own.
            fh.write(self.holder_contents() + "\n")

    def hold_remote_lock(self, path: str) -> None:
        rc, _ = self.container_shell(
            ContainerType.REMOTE, f"cat > {path} <<'EOF'\n{self.holder_contents()}\nEOF"
        )
        self.assertEqual(0, rc)

    def remote_exists(self, path: str) -> bool:
        return self.container_shell(ContainerType.REMOTE, f"[ -e {path} ]")[0] == 0

    def remote_file(self, path: str) -> str:
        rc, out = self.container_shell(ContainerType.REMOTE, f"cat {path}")
        self.assertEqual(0, rc, f"cannot read {path}")
        return out

    def local_file(self, path: str) -> str:
        with open(path) as fh:
            return fh.read()

    def remote_lock(self, **kwargs) -> Dict[str, Any]:
        return lock(REMOTE_LOCK_PATH, host=REMOTE_HOST, **kwargs)

    def nothing_synced(self) -> ExpectedData:
        expected_data = ExpectedData(DataLocation.REMOTE)
        expected_data.dirs.append(ExpectedDir(path="/data"))
        return expected_data

    # Cases --------------------------------------------------------------------

    def test_sync_to_remote(self):
        expected_data = ExpectedData(DataLocation.REMOTE)
        d1 = os.path.join(self.test_configs["test_data_dir"], "d1")
        f1_bytes = IntegrationTestUtils.create_test_file(d1, "f1.txt", 256)
        expected_data.files.append(ExpectedFile(path="/data/d1/f1.txt", bytes=f1_bytes))
        d2 = os.path.join(d1, "d2")
        f2_bytes = IntegrationTestUtils.create_test_file(d2, "f2.txt", 1024)
        expected_data.files.append(ExpectedFile(path="/data/d1/d2/f2.txt", bytes=f2_bytes))

        instance = self.start(
            [job("j1", [lock(self.local_lock_path)], [action("a1", self.rsync_to_target(d1))])]
        )
        self.assertEqual(0, instance.wait(PROCESS_TIMEOUT))
        self.validate_post_conditions(expected_data)

    def test_sync_to_local(self):
        expected_data, source_data_dir = self.get_default_test_data(DataLocation.LOCAL)
        instance = self.start(
            [job("j1", [lock(self.local_lock_path)], [action("a1", self.rsync_local(source_data_dir))])]
        )
        self.assertEqual(0, instance.wait(PROCESS_TIMEOUT))
        self.validate_post_conditions(expected_data)

    def test_waits_for_a_remote_lock_on_another_host(self):
        expected_data, source_data_dir = self.get_default_test_data(DataLocation.REMOTE)
        self.hold_remote_lock(REMOTE_LOCK_PATH)
        instance = self.start(
            [job("j1", [self.remote_lock()], [action("a1", self.rsync_to_target(source_data_dir))])]
        )
        instance.wait_for_log("waiting for lock", last_result="HELD")
        # The holder releases its lock.
        self.container_shell(ContainerType.REMOTE, f"rm {REMOTE_LOCK_PATH}")
        self.assertEqual(0, instance.wait(PROCESS_TIMEOUT))
        self.validate_post_conditions(expected_data)
        self.assertFalse(self.remote_exists(REMOTE_LOCK_PATH))

    def test_waits_for_a_local_lock(self):
        expected_data, source_data_dir = self.get_default_test_data(DataLocation.REMOTE)
        self.hold_local_lock(self.local_lock_path)
        instance = self.start(
            [job("j1", [lock(self.local_lock_path)], [action("a1", self.rsync_to_target(source_data_dir))])]
        )
        instance.wait_for_log("waiting for lock", last_result="HELD")
        os.remove(self.local_lock_path)
        self.assertEqual(0, instance.wait(PROCESS_TIMEOUT))
        self.validate_post_conditions(expected_data)

    def test_waits_for_multiple_locks(self):
        expected_data, source_data_dir = self.get_default_test_data(DataLocation.REMOTE)
        self.hold_local_lock(self.local_lock_path)
        self.hold_remote_lock(REMOTE_LOCK_PATH)
        instance = self.start(
            [
                job(
                    "j1",
                    [lock(self.local_lock_path), self.remote_lock()],
                    [action("a1", self.rsync_to_target(source_data_dir))],
                )
            ]
        )
        first = instance.wait_for_log("waiting for lock", last_result="HELD")
        # Lock key order is the same on every instance, so which lock is waited on first is fixed.
        if first["lock_path"] == self.local_lock_path:
            os.remove(self.local_lock_path)
            instance.wait_for_log("waiting for lock", last_result="HELD", lock_path=REMOTE_LOCK_PATH)
            self.container_shell(ContainerType.REMOTE, f"rm {REMOTE_LOCK_PATH}")
        else:
            self.container_shell(ContainerType.REMOTE, f"rm {REMOTE_LOCK_PATH}")
            instance.wait_for_log(
                "waiting for lock", last_result="HELD", lock_path=self.local_lock_path
            )
            os.remove(self.local_lock_path)
        self.assertEqual(0, instance.wait(PROCESS_TIMEOUT))
        self.validate_post_conditions(expected_data)

    def test_creates_local_and_remote_lock_files(self):
        go = os.path.join(self.test_configs["test_data_dir"], "go")
        instance = self.start(
            [
                job(
                    "j1",
                    [lock(self.local_lock_path), self.remote_lock()],
                    [action("a1", f"while [ ! -e {go} ]; do sleep 0.1; done")],
                )
            ]
        )
        token = instance.wait_for_log("job start")["token"]
        instance.wait_for_log("action start")
        for contents in (self.local_file(self.local_lock_path), self.remote_file(REMOTE_LOCK_PATH)):
            lines = contents.splitlines()
            self.assertIn(f"token={token}", lines)
            self.assertIn("instance_id=test-instance", lines)
            self.assertIn("job_id=j1", lines)
            self.assertIn(f"pid={instance.pid}", lines)
            self.assertIn("mode=run", lines)
        open(go, "w").close()
        self.assertEqual(0, instance.wait(PROCESS_TIMEOUT))
        self.assertFalse(os.path.exists(self.local_lock_path))
        self.assertFalse(self.remote_exists(REMOTE_LOCK_PATH))

    def test_dry_run_holds_real_remote_locks(self):
        _, source_data_dir = self.get_default_test_data(DataLocation.REMOTE)
        self.hold_remote_lock(REMOTE_LOCK_PATH_2)
        # Lock key order acquires l1 before waiting on l2, which keeps l1 held while it is read.
        instance = self.start(
            [
                job(
                    "j1",
                    [self.remote_lock(), lock(REMOTE_LOCK_PATH_2, host=REMOTE_HOST)],
                    [action("a1", self.rsync_to_target(source_data_dir))],
                )
            ],
            dry_run=True,
        )
        instance.wait_for_log("waiting for lock", last_result="HELD", lock_path=REMOTE_LOCK_PATH_2)
        lines = self.remote_file(REMOTE_LOCK_PATH).splitlines()
        self.assertIn(f"pid={instance.pid}", lines)
        self.assertIn("mode=dry-run", lines)
        self.container_shell(ContainerType.REMOTE, f"rm {REMOTE_LOCK_PATH_2}")
        self.assertEqual(0, instance.wait(PROCESS_TIMEOUT))
        self.validate_post_conditions(self.nothing_synced())
        self.assertFalse(self.remote_exists(REMOTE_LOCK_PATH))
        self.assertFalse(self.remote_exists(REMOTE_LOCK_PATH_2))

    def test_runs_a_scheduled_job(self):
        expected_data, source_data_dir = self.get_default_test_data(DataLocation.LOCAL)
        d3 = os.path.join(source_data_dir, "d2", "d3")
        f2_bytes = IntegrationTestUtils.create_test_file(d3, "f2.txt", 647)
        f2_expected_path = os.path.join(
            self.test_configs["test_local_sync_target_dir"], "d1", "d2", "d3", "f2.txt"
        )
        expected_data.files.append(ExpectedFile(path=f2_expected_path, bytes=f2_bytes))

        instance = self.start(
            [job("j1", [lock(self.local_lock_path)], [action("a1", self.rsync_local(source_data_dir))])],
            run_once=False,
        )
        # The cron schedule runs every minute.
        instance.wait_for_log("job end", timeout=90, outcome="succeeded")
        instance.signal(signal.SIGTERM)
        self.assertEqual(0, instance.wait(PROCESS_TIMEOUT))
        self.validate_post_conditions(expected_data)

    def test_runs_multiple_jobs(self):
        expected_data = ExpectedData(DataLocation.LOCAL)
        target_dir = self.test_configs["test_local_sync_target_dir"]
        data1 = os.path.join(self.test_configs["test_data_dir"], "data1")
        f1_bytes = IntegrationTestUtils.create_test_file(data1, "f1.txt", 728)
        expected_data.files.append(
            ExpectedFile(path=os.path.join(target_dir, "data1", "f1.txt"), bytes=f1_bytes)
        )
        data2 = os.path.join(self.test_configs["test_data_dir"], "data2")
        f2_bytes = IntegrationTestUtils.create_test_file(data2, "f2.txt", 963)
        expected_data.files.append(
            ExpectedFile(path=os.path.join(target_dir, "data2", "f2.txt"), bytes=f2_bytes)
        )

        lock_2 = os.path.join(self.test_configs["lock_dir"], "l2")
        instance = self.start(
            [
                job("j1", [lock(self.local_lock_path)], [action("a1", self.rsync_local(data1))]),
                job("j2", [lock(lock_2)], [action("a1", self.rsync_local(data2))]),
            ]
        )
        self.assertEqual(0, instance.wait(PROCESS_TIMEOUT))
        self.validate_post_conditions(expected_data)
        self.assertEqual(2, len(instance.messages("job end", outcome="succeeded")))

    def test_shutdown_interrupts_a_lock_wait(self):
        _, source_data_dir = self.get_default_test_data(DataLocation.REMOTE)
        self.hold_remote_lock(REMOTE_LOCK_PATH)
        instance = self.start(
            [
                job(
                    "j1",
                    [self.remote_lock(acquire_wait_time=5, acquire_timeout=600)],
                    [action("a1", self.rsync_to_target(source_data_dir))],
                )
            ]
        )
        instance.wait_for_log("waiting for lock", last_result="HELD")
        instance.signal(signal.SIGTERM)
        # Well before the next attempt would have been made.
        self.assertEqual(1, instance.wait(4))
        self.assertEqual("shutdown", instance.messages("job end")[0]["outcome"])
        self.assertEqual(self.holder_contents(), self.remote_file(REMOTE_LOCK_PATH).rstrip("\n"))
        self.validate_post_conditions(self.nothing_synced())

    def test_lock_timeout_skips_the_job(self):
        _, source_data_dir = self.get_default_test_data(DataLocation.REMOTE)
        self.hold_remote_lock(REMOTE_LOCK_PATH)
        instance = self.start(
            [
                job(
                    "j1",
                    [self.remote_lock(acquire_timeout=4)],
                    [action("a1", self.rsync_to_target(source_data_dir))],
                )
            ]
        )
        self.assertEqual(1, instance.wait(PROCESS_TIMEOUT))
        self.assertEqual("lock_timeout", instance.messages("job end")[0]["outcome"])
        self.assertEqual(self.holder_contents(), self.remote_file(REMOTE_LOCK_PATH).rstrip("\n"))
        self.validate_post_conditions(self.nothing_synced())

    def test_runs_sync_and_command_actions(self):
        expected_data, source_data_dir = self.get_default_test_data(DataLocation.REMOTE)
        script_path = os.path.join(self.test_configs["config_dir"], "test.sh")
        with open(script_path, "w") as fh:
            fh.write(TEST_SHELL_SCRIPT)
        os.chmod(script_path, os.stat(script_path).st_mode | stat.S_IXUSR)

        instance = self.start(
            [
                job(
                    "j1",
                    [lock(self.local_lock_path)],
                    [
                        action("sync", self.rsync_to_target(source_data_dir)),
                        action("script", script_path),
                        action("df", "df"),
                        action("mkdir", self.on_target("mkdir /tarballs")),
                        action("tar", self.on_target("tar -czvf /tarballs/data.tar.gz /data")),
                    ],
                )
            ]
        )
        self.assertEqual(0, instance.wait(PROCESS_TIMEOUT))
        self.validate_post_conditions(expected_data)
        rc, out = self.container_shell(ContainerType.TARGET, "stat -c '%s' /tarballs/data.tar.gz")
        self.assertEqual(0, rc)
        self.assertGreater(int(out.strip()), 0)

    def test_failed_action_aborts_job(self):
        _, source_data_dir = self.get_default_test_data(DataLocation.LOCAL)
        expected_data = ExpectedData(DataLocation.LOCAL)
        expected_data.dirs.append(ExpectedDir(path=self.test_configs["test_local_sync_target_dir"]))
        instance = self.start(
            [
                job(
                    "j1",
                    [lock(self.local_lock_path)],
                    [
                        action("bogus", "completely-bogus-command this will error out"),
                        action("sync", self.rsync_local(source_data_dir)),
                    ],
                )
            ]
        )
        self.assertEqual(1, instance.wait(PROCESS_TIMEOUT))
        self.assertEqual("action_failed", instance.messages("job end")[0]["outcome"])
        self.validate_post_conditions(expected_data)

    def test_two_instances_share_a_lock(self):
        record = os.path.join(self.test_configs["test_data_dir"], "record")

        def jobs(instance_id: str) -> List[Dict[str, Any]]:
            command = (
                f"echo 'start {instance_id}' >> {record}; sleep 2; "
                f"echo 'end {instance_id}' >> {record}"
            )
            return [job("j1", [self.remote_lock()], [action("a1", command)])]

        instances = {
            INSTANCE_ID_DEFAULT: self.start(jobs(INSTANCE_ID_DEFAULT)),
            # Each instance on a host needs its own metrics port.
            SECOND_INSTANCE_ID: self.start(
                jobs(SECOND_INSTANCE_ID),
                instance_id=SECOND_INSTANCE_ID,
                metrics=dict(port=free_port(), linger=0),
            ),
        }
        for instance in instances.values():
            self.assertEqual(0, instance.wait(PROCESS_TIMEOUT))

        with open(record) as fh:
            lines = fh.read().splitlines()
        first = lines[0].split()[1]
        (second,) = set(instances) - {first}
        # Neither instance's start falls between the other's start and end.
        self.assertEqual(
            [f"start {first}", f"end {first}", f"start {second}", f"end {second}"], lines
        )
        self.assertTrue(instances[second].messages("waiting for lock", last_result="HELD"))
        self.assertFalse(self.remote_exists(REMOTE_LOCK_PATH))

    def test_metrics_port_in_use(self):
        jobs = [job("j1", [lock(self.local_lock_path)], [action("a1", "true")])]
        first = self.start(jobs, run_once=False, cron_schedule="0 0 1 1 *")
        started = first.wait_for_log("metrics server started")
        second = self.start(jobs, instance_id=SECOND_INSTANCE_ID)
        self.assertNotEqual(0, second.wait(PROCESS_TIMEOUT))
        prefix = f"metrics port bind failed: {started['address']}:{started['port']} "
        failed = [e for e in second.logs() if e.get("message", "").startswith(prefix)]
        self.assertEqual(1, len(failed), f"no log starting {prefix!r}; log={second.log_path}")
        self.assertEqual([], second.messages("job start"))
        first.signal(signal.SIGTERM)
        self.assertEqual(0, first.wait(PROCESS_TIMEOUT))

    def test_metrics_up_at_start(self):
        port = int(self.test_configs["metrics_scraper_target_port"])
        instance = self.start(
            [job("j1", [lock(self.local_lock_path)], [action("a1", "true")])],
            run_once=False,
            cron_schedule="0 0 1 1 *",
            metrics=dict(addr="127.0.0.1", port=port, linger=0),
        )
        instance.wait_for_log("metrics server started")
        # One request, with no retry: the server listens before the log line is written.
        url = f"http://127.0.0.1:{port}/metrics"
        with urllib.request.urlopen(url, timeout=wait_timeout(5)) as response:
            self.assertEqual(200, response.status)
            self.assertIn("syncdirector_jobs_total", response.read().decode())
        instance.signal(signal.SIGTERM)
        self.assertEqual(0, instance.wait(PROCESS_TIMEOUT))

    def test_chain_and_remote_to_remote_rsync(self):
        # The test host to the target container, then the target container to remote2.
        expected_data, source_data_dir = self.get_default_test_data(DataLocation.REMOTE)
        remote2 = self.test_configs[ContainerType.REMOTE2.name_key]
        instance = self.start(
            [
                job(
                    "j1",
                    [self.remote_lock()],
                    [
                        action("to_target", self.rsync_to_target(source_data_dir)),
                        action(
                            "target_to_remote2",
                            self.on_target(f"rsync -av /data/d1 root@{remote2}:/data"),
                        ),
                    ],
                )
            ]
        )
        self.assertEqual(0, instance.wait(PROCESS_TIMEOUT))
        self.validate_post_conditions(expected_data)
        rc, out = self.container_shell(ContainerType.REMOTE2, "stat -c '%s' /data/d1/f1.txt")
        self.assertEqual(0, rc)
        self.assertEqual(expected_data.files[0].bytes, int(out.strip()))

    def test_shutdown_cap(self):
        port = int(self.test_configs["metrics_scraper_target_port"])
        linger = 5
        shutdown_timeout = 20
        mutex = f"{self.local_lock_path}.mutex"
        instance = self.start(
            [
                job(
                    "j1",
                    # Release keeps retrying past shutdown_timeout.
                    [lock(self.local_lock_path, release_timeout=600)],
                    [action("a1", "sleep 600")],
                )
            ],
            metrics=dict(addr="127.0.0.1", port=port, linger=linger),
            shutdown_timeout=shutdown_timeout,
        )
        token = instance.wait_for_log("job start")["token"]
        instance.wait_for_log("action start")
        # Holds the mutex so that every release attempt is BUSY.
        holder = subprocess.Popen(
            ["flock", mutex, "sleep", "600"],
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.addCleanup(holder.wait)

        def kill_holder():
            # Killing flock alone would leave its sleep running, holding the mutex.
            try:
                os.killpg(holder.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

        self.addCleanup(kill_holder)
        while subprocess.run(["flock", "-n", mutex, "true"]).returncode == 0:
            time.sleep(0.05)

        instance.signal(signal.SIGTERM)
        deadline = time.monotonic() + shutdown_timeout + PROCESS_TIMEOUT
        while not [
            e
            for e in instance.logs()
            if e.get("message", "").startswith("shutdown_timeout reached")
        ]:
            self.assertLess(time.monotonic(), deadline, f"no shutdown cap; log={instance.log_path}")
            self.assertIsNone(instance.proc.poll(), f"exited early; log={instance.log_path}")
            time.sleep(0.1)

        # The metrics server is still up while the instance lingers.
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=linger) as response:
            self.assertEqual(200, response.status)
            body = response.read().decode()
        self.assertIn('syncdirector_locks_left_total{', body)
        self.assertIn('reason="shutdown_timeout"', body)
        self.assertEqual(1, instance.wait(PROCESS_TIMEOUT))
        self.assertIn(f"token={token}", self.local_file(self.local_lock_path).splitlines())
