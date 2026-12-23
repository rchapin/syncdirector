# This software is released under the Revised BSD License.
# See LICENSE for details
#
# Copyright (c) 2019, Ryan Chapin, https//:www.ryanchapin.com
# All rights reserved.

import os
import random
import socket
import string
import time
from dataclasses import dataclass
from enum import Enum
from typing import List, Optional, Sequence

import docker
import paramiko
import yaml
from dataclass_wizard import JSONWizard
from fabric import Config, Connection

from syncdirector.lib.config import JobType
from syncdirector.lib.envvars import EnvVars
from syncdirector.lib.logging import Logger


class ContainerType(Enum):
    """
    Each value is the prefix of the container's keys in the test configs: `<prefix>_name` from the
    env vars, and `<prefix>_address` added once the container is started.
    """

    TARGET = "container_target"
    REMOTE = "container_remote"
    REMOTE2 = "container_remote2"

    @property
    def name_key(self) -> str:
        return f"{self.value}_name"

    @property
    def address_key(self) -> str:
        return f"{self.value}_address"


@dataclass
class RemoteHost(JSONWizard):
    user: str
    host: str
    port: str
    private_key_path: str


@dataclass
class LockFile(JSONWizard):
    type: str
    path: str


@dataclass
class RemoteLockFile(LockFile, RemoteHost):
    pass


@dataclass
class BlocksOn(JSONWizard):
    class _(JSONWizard.Meta):
        key_transform_with_dump = "SNAKE"

    type: str
    path: str
    wait_time: int
    timeout: Optional[int] = None


@dataclass
class BlocksOnRemote(BlocksOn, RemoteHost):
    pass


@dataclass
class Action(JSONWizard):
    class _(JSONWizard.Meta):
        key_transform_with_dump = "SNAKE"

    action: str
    id: str


@dataclass
class SyncAction(Action):
    source: str
    dest: str
    opts: List[str]


@dataclass
class CommandAction(Action):
    command: str
    args: Optional[List[str]] = None


@dataclass
class Job(JSONWizard):
    class _(JSONWizard.Meta):
        key_transform_with_dump = "SNAKE"

    id: str
    type: str
    lock_files: List[LockFile]
    actions: Sequence[Action] | None = None
    blocks_on: List[BlocksOn] | None = None


@dataclass
class JobRemote(Job, RemoteHost):
    pass


@dataclass
class Metrics(JSONWizard):
    class _(JSONWizard.Meta):
        key_transform_with_dump = "SNAKE"

    addr: Optional[str] = None
    port: Optional[str] = None


@dataclass
class AppConfigs(JSONWizard):
    class _(JSONWizard.Meta):
        key_transform_with_dump = "SNAKE"

    rsync_id: str
    cron_schedule: str
    pid_file_dir: str
    jobs: Sequence[Job]
    metrics: Optional[Metrics] = None


TEST_CONF_NAMED_TUPLE = "TestConfigs"
ENV_VAR_PREFIX = "SYNCDIRECTORINTTEST"
WAIT_FOR_DOCKER_SSH_SLEEP_TIME = 1
CONTAINER_SSH_PORT = 22
SETUP_HINT = "run `./run-tests.sh --setup-only` to set up the test environment"
RSYNC_ID_DEFAULT = "test_rsync"


class IntegrationTestUtils(object):

    @staticmethod
    def build_base_config(configs):
        retval = {}
        retval["pid_file_dir"] = configs.pid_dir
        return retval

    @staticmethod
    def create_test_file(output_dir, file_name, num_chars) -> int:
        """
        Will create a test file with the specified number of random characters.
        """
        chunk_size = 1024 * 1024
        # Create the dir if it does not exist
        os.makedirs(output_dir, exist_ok=True)
        output_path = os.path.join(output_dir, file_name)
        with open(output_path, "w") as fh:
            chars_written = 0
            chars_remaining = num_chars
            while chars_written < num_chars:
                chars_to_write = chunk_size if chars_remaining > chunk_size else chars_remaining
                data = "".join(
                    random.choices(string.ascii_uppercase + string.digits, k=chars_to_write)
                )
                fh.write(data)
                chars_written = chars_written + chars_to_write
                chars_remaining = chars_remaining - chars_written

        size = os.path.getsize(output_path)
        return size

    @staticmethod
    def get_test_docker_conn(test_configs, container_type: ContainerType) -> Connection:
        # lazy=True so that no Fabric or SSH config file on the test host changes the connection.
        # Fabric accepts any host key and does not read known_hosts.
        return Connection(
            host=test_configs[container_type.address_key],
            user="root",
            port=CONTAINER_SSH_PORT,
            config=Config(lazy=True),
            connect_kwargs=dict(key_filename=test_configs["ssh_identity_file"]),
        )

    @staticmethod
    def check_setup(test_configs: dict[str, str]) -> Optional[str]:
        """
        Returns a message naming what is missing from the setup that run-tests.sh does, or None.
        """
        if not test_configs:
            return f"no {ENV_VAR_PREFIX}_* env vars are set; {SETUP_HINT}"

        for key in [
            "ssh_identity_file",
            "ssh_identity_file_pub",
            "ssh_identity_file_rsa",
            "ssh_identity_file_ecdsa",
            "ssh_identity_file_encrypted",
        ]:
            path = test_configs.get(key)
            if path is None:
                return f"env var {ENV_VAR_PREFIX}_{key.upper()} is not set; {SETUP_HINT}"
            if not os.path.isfile(path):
                return f"ssh key file {path} does not exist; {SETUP_HINT}"

        image_name = test_configs.get("image_name")
        if image_name is None:
            return f"env var {ENV_VAR_PREFIX}_IMAGE_NAME is not set; {SETUP_HINT}"
        client = docker.from_env()
        try:
            client.images.get(image_name)
        except docker.errors.ImageNotFound:
            return f"docker image {image_name} does not exist; {SETUP_HINT}"
        finally:
            client.close()

        return None

    @staticmethod
    def write_known_hosts(test_configs: dict[str, str], home_dir: str) -> str:
        """
        Writes `home_dir/.ssh/known_hosts` with the host key of each running container, fetched
        from the container, and returns its path.
        """
        host_keys = paramiko.HostKeys()
        for container_type in ContainerType:
            address = test_configs[container_type.address_key]
            transport = paramiko.Transport((address, CONTAINER_SSH_PORT))
            try:
                transport.start_client()
                key = transport.get_remote_server_key()
            finally:
                transport.close()
            host_keys.add(address, key.get_name(), key)

        ssh_dir = os.path.join(home_dir, ".ssh")
        os.makedirs(ssh_dir, mode=0o700, exist_ok=True)
        path = os.path.join(ssh_dir, "known_hosts")
        host_keys.save(path)
        return path

    @staticmethod
    def is_docker_container_running(container_name, docker_client):
        container = None
        is_running = False

        containers = docker_client.containers.list(filters={"name": container_name})
        if len(containers) > 0:
            container = containers[0]
            if container.status == "running":
                is_running = True

        return container, is_running

    @staticmethod
    def get_app_configs(
        test_configs: dict[str, str], job_type: JobType, rsync_id: str | None = None
    ) -> AppConfigs:
        # Always add overriding metrics configs for the listening port so that we do not collide
        # with an instance that might be running on the developer workstation.
        match job_type:
            case JobType.LOCAL:
                retval = IntegrationTestUtils._get_local_app_configs(
                    test_configs, job_type, rsync_id
                )
                retval.metrics = Metrics(port=test_configs["metrics_scraper_target_port"])
                return retval

            case JobType.REMOTE:
                retval = IntegrationTestUtils._get_remote_app_configs(
                    test_configs, job_type, rsync_id
                )
                retval.metrics = Metrics(port=test_configs["metrics_scraper_target_port"])
                return retval
            case _:
                self.fail(f"unknown JobType; job_type={job_type}")

    @staticmethod
    def _get_local_app_configs(
        test_configs: dict[str, str], job_type: JobType, rsync_id: str | None = None
    ) -> AppConfigs:
        return AppConfigs(
            rsync_id=rsync_id if rsync_id is not None else RSYNC_ID_DEFAULT,
            cron_schedule="* * * * *",
            pid_file_dir=test_configs["pid_dir"],
            jobs=[
                Job(
                    id="local_to_local",
                    type="local",
                    lock_files=[
                        LockFile(
                            type="local",
                            path=os.path.join(test_configs["lock_dir"], "lock_file"),
                        ),
                    ],
                    actions=None,
                    blocks_on=None,
                )
            ],
        )

    @staticmethod
    def _get_remote_app_configs(
        test_configs: dict[str, str], job_type: JobType, rsync_id: str | None = None
    ) -> AppConfigs:
        return AppConfigs(
            rsync_id=rsync_id if rsync_id is not None else RSYNC_ID_DEFAULT,
            cron_schedule="* * * * *",
            pid_file_dir=test_configs["pid_dir"],
            jobs=[
                JobRemote(
                    id="local_to_container",
                    type="remote",
                    user="root",
                    host=test_configs[ContainerType.TARGET.address_key],
                    port=str(CONTAINER_SSH_PORT),
                    private_key_path=test_configs["ssh_identity_file"],
                    lock_files=[
                        LockFile(
                            type="local",
                            path=os.path.join(test_configs["lock_dir"], "lock_file"),
                        ),
                    ],
                    actions=None,
                    blocks_on=None,
                )
            ],
        )

    @staticmethod
    def get_test_configs(logger: Logger) -> dict[str, str]:
        """
        Returns a dict of the env vars exported that are prefixed by the ENV_VAR_PREFIX string.
        """
        env_vars = EnvVars.get_env_vars(ENV_VAR_PREFIX)
        retval = {}

        logger.info("Generating test configs dict with env_vars")
        for k, v in env_vars.items():
            # Generate a key by removing the prefix and converting to lower-case
            key = k.replace(f"{ENV_VAR_PREFIX}_", "").lower()
            logger.info("envvar", envvar_key=k, envvar_value=v)
            retval[key] = v

        # Generate a log message of all of the test config values.
        entries = [f"{k}:{v}" for k, v in sorted(retval.items())]
        log_msg = "\n".join(entries)
        return retval

    @staticmethod
    def restart_docker_containers(logger: Logger, configs: dict[str, str]):
        client = docker.from_env()
        IntegrationTestUtils.stop_docker_containers(logger, configs, client)
        IntegrationTestUtils.start_docker_containers(logger, configs, client)
        client.close()

    @staticmethod
    def remove_nulls_from_dict(d):
        retval = {}
        for k, v in d.items():
            if isinstance(v, dict):
                sub_dict = IntegrationTestUtils.remove_nulls_from_dict(v)
                if sub_dict is not None:
                    retval[k] = sub_dict
            elif isinstance(v, list):
                clean_list = []
                for e in v:
                    if isinstance(e, dict):
                        sub_dict = IntegrationTestUtils.remove_nulls_from_dict(e)
                        if sub_dict is not None:
                            clean_list.append(sub_dict)
                    elif e is not None:
                        clean_list.append(e)
                if len(clean_list) > 0:
                    retval[k] = clean_list
            elif v is not None:
                retval[k] = v

        return retval

    @staticmethod
    def set_env_vars(env_vars: dict) -> None:
        for k, v in env_vars.items():
            os.environ[k] = v

    @staticmethod
    def unset_env_vars(env_vars: dict) -> None:
        for k in env_vars.keys():
            os.environ.pop(k)

    @staticmethod
    def start_docker_containers(logger: Logger, test_configs, docker_client):
        """
        Starts each container on the test network and adds its address there to test_configs.
        """
        network_name = test_configs["docker_network_name"]
        networks = docker_client.networks.list(names=[network_name])
        if len(networks) == 0:
            docker_client.networks.create(network_name, driver="bridge")

        timeout = float(test_configs["waitfor_timeout_seconds"])
        for container_type in ContainerType:
            name = test_configs[container_type.name_key]
            container = docker_client.containers.run(
                test_configs["image_name"],
                detach=True,
                name=name,
                hostname=name,
                network=network_name,
                auto_remove=True,
            )
            container.reload()
            address = container.attrs["NetworkSettings"]["Networks"][network_name]["IPAddress"]
            test_configs[container_type.address_key] = address

            IntegrationTestUtils.wait_for_docker_ssh(logger, address, timeout)

    @staticmethod
    def stop_docker_containers(logger: Logger, test_configs: dict[str, str], docker_client=None):
        client = docker_client if docker_client is not None else docker.from_env()

        for container_type in ContainerType:
            container_name = test_configs[container_type.name_key]
            container, is_running = IntegrationTestUtils.is_docker_container_running(
                container_name, client
            )
            if container and is_running:
                # Blocks until the container has stopped.
                container.stop()
                logger.info("Test docker container stopped", container_name=container_name)

        if docker_client is None and client is not None:
            client.close()

    @staticmethod
    def wait_for_docker_ssh(logger: Logger, address: str, timeout: float) -> None:
        deadline = time.monotonic() + timeout
        while True:
            try:
                with socket.create_connection((address, CONTAINER_SSH_PORT), timeout=1):
                    pass
                logger.info(
                    "Test docker container is accepting ssh connections", address=address
                )
                return
            except OSError as e:
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"test docker container is not accepting ssh connections; "
                        f"address={address}, port={CONTAINER_SSH_PORT}, timeout={timeout}"
                    ) from e
                logger.info(
                    "Test docker container is not yet listening for ssh connections, sleeping",
                    address=address,
                    seconds=WAIT_FOR_DOCKER_SSH_SLEEP_TIME,
                )
                time.sleep(WAIT_FOR_DOCKER_SSH_SLEEP_TIME)

    @staticmethod
    def write_app_configs(test_configs, app_configs: AppConfigs):
        c = app_configs.to_dict(skip_defaults=True)
        c = IntegrationTestUtils.remove_nulls_from_dict(c)
        output_path = os.path.join(test_configs["config_dir"], test_configs["config_file"])
        IntegrationTestUtils.write_yaml_file(output_path, c)

    @staticmethod
    def write_yaml_file(output_path, data):
        with open(output_path, "w") as fh:
            yaml.dump(data, fh)
