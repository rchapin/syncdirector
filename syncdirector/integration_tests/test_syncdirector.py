# This software is released under the Revised BSD License.
# See LICENSE for details
#
# Copyright (c) 2019, Ryan Chapin, https//:www.ryanchapin.com
# All rights reserved.

import fcntl
import os
import signal
import stat
import uuid
from typing import Any, Dict, List, Optional

from syncdirector.integration_tests.int_test_utils import (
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
)
from syncdirector.integration_tests.test_lock_scripts_remote import RemoteLockITBase
from syncdirector.lib.lock_scripts import LockFileContents
from syncdirector.tests.instance_process import InstanceProcess

# Long enough for a start-up, a job, and a shutdown.
PROCESS_TIMEOUT = 60
REMOTE_HOST = "remote"
REMOTE_LOCK_PATH = "/var/tmp/l1"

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
        self.pid_file = os.path.join(
            self.test_configs["pid_dir"], "syncdirector-test-instance.pid"
        )

    # Helpers ------------------------------------------------------------------

    def hosts(self) -> Dict[str, Any]:
        return {REMOTE_HOST: IntegrationTestUtils.host_entry(self.test_configs, ContainerType.REMOTE)}

    def start(
        self, jobs: List[Dict[str, Any]], run_once: bool = True, **kwargs
    ) -> InstanceProcess:
        app_config = IntegrationTestUtils.app_config(
            self.test_configs, jobs, hosts=self.hosts(), **kwargs
        )
        config_path = IntegrationTestUtils.write_app_config(self.test_configs, app_config)
        log_path = os.path.join(
            self.test_configs["config_dir"], f"instance-{uuid.uuid4().hex[:8]}.log"
        )
        instance = InstanceProcess(config_path, log_path, home_dir=self.home_dir, run_once=run_once)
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

    def remote_file(self, path: str) -> Optional[str]:
        rc, out = self.container_shell(ContainerType.REMOTE, f"cat {path}")
        return out if rc == 0 else None

    def local_file(self, path: str) -> Optional[str]:
        try:
            with open(path) as fh:
                return fh.read()
        except FileNotFoundError:
            return None

    def remote_lock(self, **kwargs) -> Dict[str, Any]:
        return lock(REMOTE_LOCK_PATH, host=REMOTE_HOST, **kwargs)

    def nothing_synced(self) -> ExpectedData:
        expected_data = ExpectedData(DataLocation.REMOTE)
        expected_data.dirs.append(ExpectedDir(path="/data"))
        return expected_data

    # Cases --------------------------------------------------------------------

    def test_does_not_start_while_the_pid_file_is_locked(self):
        _, source_data_dir = self.get_default_test_data(DataLocation.REMOTE)
        with open(self.pid_file, "w") as fh:
            fh.write("1\n")
        fd = os.open(self.pid_file, os.O_RDWR)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

        instance = self.start(
            [job("j1", [lock(self.local_lock_path)], [action("a1", self.rsync_to_target(source_data_dir))])]
        )
        self.assertEqual(1, instance.wait(PROCESS_TIMEOUT))
        with open(self.pid_file) as fh:
            self.assertEqual("1\n", fh.read())
        self.validate_post_conditions(self.nothing_synced())

    def test_starts_with_a_pid_file_left_by_a_dead_instance(self):
        expected_data, source_data_dir = self.get_default_test_data(DataLocation.REMOTE)
        # A pid now used by a live process that is not an instance.
        with open(self.pid_file, "w") as fh:
            fh.write("1\n")
        instance = self.start(
            [job("j1", [lock(self.local_lock_path)], [action("a1", self.rsync_to_target(source_data_dir))])]
        )
        self.assertEqual(0, instance.wait(PROCESS_TIMEOUT))
        self.validate_post_conditions(expected_data)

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
        self.assertIsNone(self.remote_file(REMOTE_LOCK_PATH))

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
        self.assertIsNone(self.local_file(self.local_lock_path))
        self.assertIsNone(self.remote_file(REMOTE_LOCK_PATH))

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
