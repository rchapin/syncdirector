# This software is released under the Revised BSD License.
# See LICENSE for details
#
# Copyright (c) 2019-2026, Ryan Chapin, https://www.ryanchapin.com
# All rights reserved.

import os
import threading
import uuid
from typing import Dict
from unittest import mock

import paramiko
import structlog
from prometheus_client import REGISTRY

from syncdirector.integration_tests.int_test_utils import (
    LOCAL_HOST,
    ContainerType,
    IntegrationTestUtils,
)
from syncdirector.integration_tests.it_base import RemoteLockITBase
from syncdirector.lib import config
from syncdirector.lib.enums import JobOutcome
from syncdirector.lib.lock_runner import RemoteRunner
from syncdirector.lib.locks import JobLocks

INSTANCE_ID = "test-instance"
LOCK_PATH = "/var/tmp/l1"
HOST_NAME = "remote"


class RemoteJobLocksTest(RemoteLockITBase):

    def setUp(self):
        super().setUp()
        self.job_id = f"job-{uuid.uuid4().hex[:8]}"
        self.token = str(uuid.uuid4())
        self.address = self.test_configs[ContainerType.REMOTE.address_key]

    def job_locks(self, runner: RemoteRunner, **lock_kwargs) -> JobLocks:
        lock = dict(
            type="remote",
            host=HOST_NAME,
            path=LOCK_PATH,
            acquire_wait_time=1,
            acquire_timeout=10,
            release_wait_time=1,
            release_timeout=10,
        )
        lock.update(lock_kwargs)
        host = runner.host
        c = config.validate_config(
            dict(
                instance_id=INSTANCE_ID,
                local_host=LOCAL_HOST,
                cron_schedule="0 2 * * *",
                hosts={
                    HOST_NAME: dict(
                        user=host.user,
                        address=host.address,
                        port=host.port,
                        private_ssh_key=host.private_ssh_key,
                    )
                },
                jobs=[
                    dict(
                        id=self.job_id,
                        locks=[lock],
                        actions=[dict(id="a1", command="true")],
                    )
                ],
            )
        )
        return JobLocks(
            logger=structlog.get_logger("remote-locks-test"),
            config=c,
            job=c.jobs[0],
            token=self.token,
            mode="run",
            shutdown=threading.Event(),
            runner_for=lambda lock: runner,
        )

    def metric(self, name: str, **labels) -> float:
        value = REGISTRY.get_sample_value(
            name,
            dict(
                instance_id=INSTANCE_ID,
                job_id=self.job_id,
                lock_host=self.address,
                lock_path=LOCK_PATH,
                **labels,
            ),
        )
        return 0 if value is None else value

    def attempts(self, op: str, result: str) -> float:
        return self.metric("syncdirector_lock_attempts_total", operation=op, result=result)

    def lock_exists(self) -> bool:
        return self.container_shell(ContainerType.REMOTE, f"[ -e {LOCK_PATH} ]")[0] == 0

    def lock_file(self) -> str:
        rc, out = self.container_shell(ContainerType.REMOTE, f"cat {LOCK_PATH}")
        self.assertEqual(0, rc, f"cannot read {LOCK_PATH}")
        return out

    def write_known_hosts(self, keys: Dict[str, paramiko.PKey]) -> None:
        host_keys = paramiko.HostKeys()
        for address, key in keys.items():
            host_keys.add(address, key.get_name(), key)
        host_keys.save(self.known_hosts_path)

    def other_container_key(self) -> paramiko.PKey:
        return IntegrationTestUtils.fetch_host_key(
            self.test_configs[ContainerType.REMOTE2.address_key]
        )

    def refuse_logins(self) -> None:
        rc, _ = self.container_shell(ContainerType.REMOTE, "rm /root/.ssh/authorized_keys")
        self.assertEqual(0, rc)

    def assert_acquire_fails_once(self, runner: RemoteRunner, result: str) -> None:
        locks = self.job_locks(runner)
        self.assertEqual(JobOutcome.ACQUIRE_ERROR, locks.acquire_all())
        self.assertEqual(1, self.attempts("acquire", result))
        self.assertFalse(locks.release_all())
        self.assertEqual(0, self.attempts("release", "ABSENT"))
        self.assertEqual(0, self.attempts("release", "RELEASED"))

    # Cases --------------------------------------------------------------------

    def test_acquire_and_release(self):
        locks = self.job_locks(self.remote_runner(ContainerType.REMOTE))
        self.assertIsNone(locks.acquire_all())
        self.assertIn(f"token={self.token}\n", self.lock_file())
        self.assertFalse(locks.release_all())
        self.assertFalse(self.lock_exists())

    def test_acquire_host_key_unknown(self):
        self.write_known_hosts({})
        self.assert_acquire_fails_once(self.remote_runner(ContainerType.REMOTE), "HOSTKEY")

    def test_acquire_host_key_differs(self):
        self.write_known_hosts({self.address: self.other_container_key()})
        self.assert_acquire_fails_once(self.remote_runner(ContainerType.REMOTE), "HOSTKEY")

    def test_acquire_key_refused(self):
        for suffix in ("rsa", "ecdsa"):
            with self.subTest(msg=suffix):
                self.job_id = f"job-{uuid.uuid4().hex[:8]}"
                runner = self.remote_runner(
                    ContainerType.REMOTE, self.test_configs[f"ssh_identity_file_{suffix}"]
                )
                self.assert_acquire_fails_once(runner, "AUTH")
        with self.subTest(msg="ed25519"):
            self.job_id = f"job-{uuid.uuid4().hex[:8]}"
            self.refuse_logins()
            self.assert_acquire_fails_once(self.remote_runner(ContainerType.REMOTE), "AUTH")

    def test_release_host_key_changed(self):
        locks = self.job_locks(self.remote_runner(ContainerType.REMOTE))
        self.assertIsNone(locks.acquire_all())
        self.write_known_hosts({self.address: self.other_container_key()})
        self.assertTrue(locks.release_all())
        self.assertEqual(1, self.attempts("release", "HOSTKEY"))
        self.assertEqual(1, self.metric("syncdirector_releases_given_up_total", reason="HOSTKEY"))
        self.assertIn(f"token={self.token}\n", self.lock_file())

    def test_release_key_removed(self):
        locks = self.job_locks(self.remote_runner(ContainerType.REMOTE), release_timeout=3)
        self.assertIsNone(locks.acquire_all())
        self.refuse_logins()
        self.assertTrue(locks.release_all())
        self.assertGreaterEqual(self.attempts("release", "AUTH"), 2)
        self.assertEqual(1, self.metric("syncdirector_releases_given_up_total", reason="TIMEOUT"))

    def test_config_files_ignored(self):
        # Each of these would send the connection elsewhere, or fail it, if it were read.
        ssh_config = (
            f"Host {self.address}\n"
            "    HostName 192.0.2.1\n"
            "    ProxyJump nobody@192.0.2.2\n"
            "    IdentityFile /nonexistent/key\n"
        )
        with open(os.path.join(self.home_dir, ".ssh", "config"), "w") as fh:
            fh.write(ssh_config)
        with open(os.path.join(self.home_dir, ".fabric.yaml"), "w") as fh:
            fh.write("timeouts:\n  connect: 0.0001\n")
        runner = self.remote_runner(ContainerType.REMOTE)
        # The service user's own known_hosts, as syncdirector uses it.
        runner.known_hosts_path = None
        with mock.patch.dict(os.environ, {"HOME": self.home_dir}):
            locks = self.job_locks(runner)
            self.assertIsNone(locks.acquire_all())
            self.assertIn(f"token={self.token}\n", self.lock_file())
            self.assertFalse(locks.release_all())
        self.assertFalse(self.lock_exists())
