# This software is released under the Revised BSD License.
# See LICENSE for details
#
# Copyright (c) 2019-2026, Ryan Chapin, https://www.ryanchapin.com
# All rights reserved.

import os
from typing import List, Tuple

import paramiko

from syncdirector.integration_tests.int_test_utils import (
    CONTAINER_SSH_PORT,
    ContainerType,
    IntegrationTestUtils,
)
from syncdirector.integration_tests.it_base import ITBase
from syncdirector.lib.config import HostConfig
from syncdirector.lib.lock_runner import RemoteRunner
from syncdirector.tests.lock_script_cases import LockScriptCases


class RemoteLockITBase(ITBase):
    """
    Starts the containers, and builds a RemoteRunner for a container as syncdirector does, with a
    known_hosts holding the containers' host keys.
    """

    def setUp(self):
        super().setUp()
        # A cleanup rather than tearDown, so that it runs after the cleanups the tests register,
        # which may still need the containers.
        self.addCleanup(self.stop)
        self.home_dir = self.make_instance_home()
        self.known_hosts_path = os.path.join(self.home_dir, ".ssh", "known_hosts")

    def stop(self) -> None:
        self.metrics_scraper.shutdown()
        IntegrationTestUtils.stop_docker_containers(self.logger, self.test_configs)

    def host_config(self, container_type: ContainerType, key_path: str | None = None) -> HostConfig:
        return HostConfig(
            user="root",
            address=self.test_configs[container_type.address_key],
            port=CONTAINER_SSH_PORT,
            private_ssh_key=key_path or self.test_configs["ssh_identity_file"],
        )

    def remote_runner(
        self, container_type: ContainerType, key_path: str | None = None
    ) -> RemoteRunner:
        host = self.host_config(container_type, key_path)
        return RemoteRunner(
            host, paramiko.PKey.from_path(host.private_ssh_key), self.known_hosts_path
        )

    def container_shell(self, container_type: ContainerType, cmd: str) -> Tuple[int, str]:
        conn = IntegrationTestUtils.get_test_docker_conn(self.test_configs, container_type)
        try:
            result = conn.run(cmd, warn=True, hide=True, in_stream=False)
            return result.exited, result.stdout
        finally:
            conn.close()


class RemoteLockScriptTest(LockScriptCases, RemoteLockITBase):
    """The lock script cases, run in a container, whose root login shell is busybox ash."""

    def setUp(self):
        RemoteLockITBase.setUp(self)
        self.runner = self.remote_runner(ContainerType.REMOTE)
        LockScriptCases.setUp(self)

    def shell(self, cmd: str) -> Tuple[int, str]:
        return self.container_shell(ContainerType.REMOTE, cmd)

    def run_script(self, argv: List[str]) -> str:
        returncode, stdout = self.runner.run_raw(argv)
        self.assertEqual(0, returncode)
        return stdout
