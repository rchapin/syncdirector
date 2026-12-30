# This software is released under the Revised BSD License.
# See LICENSE for details
#
# Copyright (c) 2019-2026, Ryan Chapin, https://www.ryanchapin.com
# All rights reserved.

import os
import shutil
import tempfile
import unittest
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict
from unittest import mock

import yaml
from apscheduler.triggers.cron import CronTrigger

from syncdirector.lib import config
from syncdirector.lib.config import ConfigError, LocalLock, RemoteLock
from syncdirector.lib.envvars import EnvVars

LOCAL_HOST = "inst.example.com"
EXAMPLE_CONFIG_PATH = Path(__file__).parent.parent / "resources" / "syncdirector.yaml"

# The key files are written by run-tests.sh.
TEST_ENV_VAR_PREFIX = "SYNCDIRECTORINTTEST"
SETUP_HINT = "run `./run-tests.sh --setup-only` to set up the test environment"

TIMING_KEYS = ("acquire_wait_time", "acquire_timeout", "release_wait_time", "release_timeout")


def lock(path: str, **kwargs) -> Dict[str, Any]:
    retval = dict(
        type="local",
        path=path,
        acquire_wait_time=1,
        acquire_timeout=10,
        release_wait_time=1,
        release_timeout=10,
    )
    retval.update(kwargs)
    return retval


def remote_lock(path: str, host: str = "backup01") -> Dict[str, Any]:
    return lock(path, type="remote", host=host)


def job(job_id: str, locks) -> Dict[str, Any]:
    return dict(id=job_id, locks=locks, actions=[dict(id="a1", command="true")])


def base_config() -> Dict[str, Any]:
    return dict(
        instance_id="nightly-a",
        local_host=LOCAL_HOST,
        cron_schedule="0 2 * * *",
        hosts=dict(
            backup01=dict(
                user="root",
                address="backup01.example.com",
                private_ssh_key="/path/to/key",
            ),
        ),
        jobs=[job("nightly", [remote_lock("/locks/a"), lock("/locks/b")])],
    )


Mutate = Callable[[Dict[str, Any]], None]


@dataclass
class InvalidCase:
    name: str
    mutate: Mutate
    # Text the error must contain, naming the field or entry.
    expected: str


def set_key(*path_and_value) -> Mutate:
    *path, value = path_and_value

    def mutate(c: Dict[str, Any]) -> None:
        target = c
        for p in path[:-1]:
            target = target[p]
        target[path[-1]] = value

    return mutate


def del_key(*path) -> Mutate:
    def mutate(c: Dict[str, Any]) -> None:
        target = c
        for p in path[:-1]:
            target = target[p]
        del target[path[-1]]

    return mutate


def append(*path_and_value) -> Mutate:
    *path, value = path_and_value

    def mutate(c: Dict[str, Any]) -> None:
        target = c
        for p in path:
            target = target[p]
        target.append(value)

    return mutate


def all_of(*mutations: Mutate) -> Mutate:
    def mutate(c: Dict[str, Any]) -> None:
        for m in mutations:
            m(c)

    return mutate


INVALID_CASES = [
    # Every model forbids unknown keys.
    InvalidCase("unknown top-level key", set_key("instance", "x"), "instance: Extra"),
    InvalidCase("unknown metrics key", set_key("metrics", dict(prt=1)), "metrics.prt: Extra"),
    InvalidCase(
        "unknown host key",
        set_key("hosts", "backup01", "adress", "x"),
        "hosts.backup01.adress: Extra",
    ),
    InvalidCase(
        "unknown job key", set_key("jobs", 0, "lock_files", []), "jobs.0.lock_files: Extra"
    ),
    InvalidCase(
        "unknown lock key",
        set_key("jobs", 0, "locks", 1, "acquire_wait_tme", 1),
        "jobs.0.locks.1.local.acquire_wait_tme: Extra",
    ),
    InvalidCase(
        "unknown action key",
        set_key("jobs", 0, "actions", 0, "local_command", "x"),
        "jobs.0.actions.0.local_command: Extra",
    ),
    # instance_id
    InvalidCase("instance_id missing", del_key("instance_id"), "instance_id: Field required"),
    InvalidCase("instance_id bad chars", set_key("instance_id", "a b"), "instance_id: String"),
    InvalidCase("instance_id empty", set_key("instance_id", ""), "instance_id: String"),
    InvalidCase("instance_id not a string", set_key("instance_id", 1), "instance_id: Input"),
    # local_host follows the address rules, which are tested under hosts.
    InvalidCase("local_host missing", del_key("local_host"), "local_host: Field required"),
    InvalidCase(
        "local_host empty",
        set_key("local_host", ""),
        "local_host: Value error, must be a bare host name",
    ),
    InvalidCase(
        "local_host not lowercase",
        set_key("local_host", "Inst.example.com"),
        "local_host: Value error, must be lowercase",
    ),
    InvalidCase(
        "local_host with port",
        set_key("local_host", "inst.example.com:22"),
        "local_host: Value error, must be a bare host name",
    ),
    # cron_schedule
    InvalidCase("cron_schedule missing", del_key("cron_schedule"), "cron_schedule: Field"),
    InvalidCase(
        "cron_schedule too few fields", set_key("cron_schedule", "* * *"), "cron_schedule: Value"
    ),
    InvalidCase(
        "cron_schedule bad minute", set_key("cron_schedule", "61 * * * *"), "cron_schedule: Value"
    ),
    # timezone
    InvalidCase("timezone unknown", set_key("timezone", "Nowhere/Bogus"), "timezone: Value"),
    InvalidCase("timezone empty", set_key("timezone", ""), "timezone: Value"),
    # shutdown_timeout
    InvalidCase("shutdown_timeout zero", set_key("shutdown_timeout", 0), "shutdown_timeout: Input"),
    InvalidCase(
        "shutdown_timeout string", set_key("shutdown_timeout", "60"), "shutdown_timeout: Input"
    ),
    # kill_grace
    InvalidCase(
        "kill_grace over half of the default shutdown_timeout",
        set_key("kill_grace", 31),
        "kill_grace: must be at most half of shutdown_timeout (60s)",
    ),
    InvalidCase("kill_grace zero", set_key("kill_grace", 0), "kill_grace: Input"),
    InvalidCase("kill_grace string", set_key("kill_grace", "10"), "kill_grace: Input"),
    # metrics
    InvalidCase("metrics port zero", set_key("metrics", dict(port=0)), "metrics.port"),
    InvalidCase("metrics port too big", set_key("metrics", dict(port=65536)), "metrics.port"),
    InvalidCase("metrics linger negative", set_key("metrics", dict(linger=-1)), "metrics.linger"),
    # hosts
    InvalidCase(
        "host user missing",
        del_key("hosts", "backup01", "user"),
        "hosts.backup01.user: Field required",
    ),
    InvalidCase(
        "host address missing",
        del_key("hosts", "backup01", "address"),
        "hosts.backup01.address: Field required",
    ),
    InvalidCase(
        "host private_ssh_key missing",
        del_key("hosts", "backup01", "private_ssh_key"),
        "hosts.backup01.private_ssh_key: Field required",
    ),
    InvalidCase(
        "host address not lowercase",
        set_key("hosts", "backup01", "address", "Backup01.example.com"),
        "hosts.backup01.address: Value error, must be lowercase",
    ),
    InvalidCase(
        "host user empty",
        set_key("hosts", "backup01", "user", ""),
        "hosts.backup01.user: String should have at least 1 character",
    ),
    InvalidCase(
        "host address with user",
        set_key("hosts", "backup01", "address", "root@backup01.example.com"),
        "hosts.backup01.address: Value error, must be a bare host name",
    ),
    InvalidCase(
        "host address with port",
        set_key("hosts", "backup01", "address", "backup01.example.com:2222"),
        "hosts.backup01.address: Value error, must be a bare host name",
    ),
    InvalidCase(
        "host address with whitespace",
        set_key("hosts", "backup01", "address", "backup01.example.com "),
        "hosts.backup01.address: Value error, must be a bare host name",
    ),
    InvalidCase(
        "host port too big", set_key("hosts", "backup01", "port", 65536), "hosts.backup01.port"
    ),
    # jobs
    InvalidCase("jobs missing", del_key("jobs"), "jobs: Field required"),
    InvalidCase("jobs empty", set_key("jobs", []), "jobs: List should have at least 1"),
    InvalidCase("job id missing", del_key("jobs", 0, "id"), "jobs.0.id: Field required"),
    InvalidCase("job id bad chars", set_key("jobs", 0, "id", "a/b"), "jobs.0.id: String"),
    InvalidCase(
        "job id duplicate",
        append("jobs", job("nightly", [lock("/locks/c")])),
        "jobs.1.id: duplicate job id 'nightly'",
    ),
    # locks
    InvalidCase("locks missing", del_key("jobs", 0, "locks"), "jobs.0.locks: Field required"),
    InvalidCase("locks empty", set_key("jobs", 0, "locks", []), "jobs.0.locks: List"),
    InvalidCase(
        "lock type unknown",
        set_key("jobs", 0, "locks", 1, "type", "nfs"),
        "jobs.0.locks.1: Input tag 'nfs'",
    ),
    InvalidCase(
        "lock type missing",
        del_key("jobs", 0, "locks", 1, "type"),
        "jobs.0.locks.1: Unable to extract tag",
    ),
    InvalidCase(
        "host on a local lock",
        set_key("jobs", 0, "locks", 1, "host", "backup01"),
        "jobs.0.locks.1.local.host: Extra inputs are not permitted",
    ),
    InvalidCase(
        "host missing on a remote lock",
        del_key("jobs", 0, "locks", 0, "host"),
        "jobs.0.locks.0.remote.host: Field required",
    ),
    InvalidCase(
        "remote lock names no hosts entry",
        set_key("jobs", 0, "locks", 0, "host", "backup02"),
        "jobs.0.locks.0.host: names no entry in hosts: 'backup02'",
    ),
    InvalidCase(
        "remote lock with no hosts",
        del_key("hosts"),
        "jobs.0.locks.0.host: names no entry in hosts: 'backup01'",
    ),
    # Lock paths
    *[
        InvalidCase(
            f"path {name}",
            set_key("jobs", 0, "locks", 1, "path", path),
            f"jobs.0.locks.1.local.path: Value error, {expected}",
        )
        for name, path, expected in (
            ("relative", "locks/b", "must be absolute"),
            ("root", "/", "must not be /"),
            ("trailing slash", "/locks/b/", "must be normalized"),
            ("double slash", "/locks//b", "must be normalized"),
            ("leading double slash", "//locks/b", "must be normalized"),
            ("dot", "/locks/./b", "must be normalized"),
            ("dot dot", "/locks/../b", "must be normalized"),
            ("with a quote", "/locks/it's", "must not contain '"),
            ("ending in .mutex", "/locks/b.mutex", "basename must not end in"),
            ("ending in .tmp", "/locks/b.tmp", "basename must not end in"),
        )
    ],
    InvalidCase(
        "path nested under another lock in the job",
        append("jobs", 0, "locks", lock("/locks/b/c")),
        "jobs.0.locks.2.path: nested under the lock path at jobs.0.locks.1",
    ),
    InvalidCase(
        "path nested under a lock in another job",
        append("jobs", job("other", [lock("/locks/b/c")])),
        "jobs.1.locks.0.path: nested under the lock path at jobs.0.locks.1",
    ),
    InvalidCase(
        "two local locks with the same path in a job",
        set_key("jobs", 0, "locks", 0, lock("/locks/b")),
        "jobs.0.locks.1: another lock in the job has the same lock host and path",
    ),
    InvalidCase(
        "a local and a remote lock with the same lock key in a job",
        all_of(
            set_key("hosts", "backup01", "address", LOCAL_HOST),
            set_key("jobs", 0, "locks", 0, "path", "/locks/b"),
        ),
        "jobs.0.locks.1: another lock in the job has the same lock host and path: "
        f"('{LOCAL_HOST}', '/locks/b')",
    ),
    # Lock timing keys
    *[
        InvalidCase(
            f"{key} missing",
            del_key("jobs", 0, "locks", 1, key),
            f"jobs.0.locks.1.local.{key}: Field required",
        )
        for key in TIMING_KEYS
    ],
    *[
        InvalidCase(
            f"{key} {value!r}",
            set_key("jobs", 0, "locks", 1, key, value),
            f"jobs.0.locks.1.local.{key}: Input should be",
        )
        for key in TIMING_KEYS
        for value in (0, -1, 1.5, "60", True)
    ],
    # actions
    InvalidCase(
        "actions missing", del_key("jobs", 0, "actions"), "jobs.0.actions: Field required"
    ),
    InvalidCase("actions empty", set_key("jobs", 0, "actions", []), "jobs.0.actions: List"),
    InvalidCase(
        "action id missing",
        del_key("jobs", 0, "actions", 0, "id"),
        "jobs.0.actions.0.id: Field required",
    ),
    InvalidCase(
        "action id bad chars",
        set_key("jobs", 0, "actions", 0, "id", "a b"),
        "jobs.0.actions.0.id: String",
    ),
    InvalidCase(
        "action id duplicate",
        append("jobs", 0, "actions", dict(id="a1", command="false")),
        "jobs.0: Value error, actions.1.id: duplicate action id 'a1'",
    ),
    InvalidCase(
        "command missing",
        del_key("jobs", 0, "actions", 0, "command"),
        "jobs.0.actions.0.command: Field required",
    ),
]


class ConfigTest(unittest.TestCase):

    def validate(self, c: Dict[str, Any]) -> config.AppConfig:
        return config.validate_config(c)

    def test_valid_config_and_defaults(self):
        actual = self.validate(base_config())
        self.assertEqual("/etc/syncdirector", actual.pid_file_dir)
        self.assertEqual(60, actual.shutdown_timeout)
        self.assertEqual(10, actual.kill_grace)
        self.assertEqual("0.0.0.0", actual.metrics.addr)
        self.assertEqual(9090, actual.metrics.port)
        self.assertEqual(0, actual.metrics.linger)
        self.assertEqual(22, actual.hosts["backup01"].port)
        self.assertIsInstance(actual.jobs[0].locks[0], RemoteLock)
        self.assertIsInstance(actual.jobs[0].locks[1], LocalLock)

    def test_example_config_validates(self):
        with open(EXAMPLE_CONFIG_PATH) as fh:
            data = yaml.safe_load(fh)
        self.validate(data)

    def test_invalid(self):
        for case in INVALID_CASES:
            with self.subTest(msg=case.name):
                c = base_config()
                case.mutate(c)
                with self.assertRaises(ConfigError) as cm:
                    self.validate(c)
                self.assertIn(case.expected, str(cm.exception))

    def test_kill_grace_follows_shutdown_timeout(self):
        c = base_config()
        c["kill_grace"] = 30
        self.assertEqual(30, self.validate(c).kill_grace)
        c["shutdown_timeout"] = 59
        with self.assertRaises(ConfigError) as cm:
            self.validate(c)
        self.assertIn(
            "kill_grace: must be at most half of shutdown_timeout (59s)", str(cm.exception)
        )

    def test_lock_keys(self):
        c = base_config()
        # The same path on two lock hosts is two locks.
        c["jobs"][0]["locks"].append(remote_lock("/locks/b"))
        # A lock shared by two jobs, and a path nested under a lock path on another lock host.
        c["jobs"].append(job("other", [lock("/locks/b"), lock("/locks/a/c")]))
        actual = self.validate(c)
        self.assertEqual(LOCAL_HOST, actual.local_host)
        self.assertEqual(
            [
                ("backup01.example.com", "/locks/a"),
                (LOCAL_HOST, "/locks/b"),
                ("backup01.example.com", "/locks/b"),
            ],
            [actual.lock_key(lock) for lock in actual.jobs[0].locks],
        )

    def test_cron_day_of_week_numbering(self):
        # As the cron_schedule comment states: APScheduler's day-of-week 0 is Monday, not Sunday.
        wednesday = datetime(2026, 12, 23, tzinfo=timezone.utc)
        for expr, expected in (
            ("0 0 * * 0", datetime(2026, 12, 28, tzinfo=timezone.utc)),
            ("0 0 * * 6", datetime(2026, 12, 27, tzinfo=timezone.utc)),
            ("0 0 * * sun", datetime(2026, 12, 27, tzinfo=timezone.utc)),
        ):
            with self.subTest(msg=expr):
                c = base_config()
                c["cron_schedule"] = expr
                trigger = CronTrigger.from_crontab(self.validate(c).cron_schedule, timezone.utc)
                self.assertEqual(expected, trigger.get_next_fire_time(None, wednesday))

    def test_timezone(self):
        c = base_config()
        self.assertIsNone(self.validate(c).tz())
        # 02:00 in New York, in winter, is 07:00 UTC.
        c["timezone"] = "America/New_York"
        actual = self.validate(c)
        trigger = CronTrigger.from_crontab(actual.cron_schedule, timezone=actual.tz())
        self.assertEqual(
            datetime(2026, 12, 24, 7, tzinfo=timezone.utc),
            trigger.get_next_fire_time(None, datetime(2026, 12, 23, tzinfo=timezone.utc)),
        )

    def test_ipv6_address(self):
        c = base_config()
        c["hosts"]["backup01"]["address"] = "fd00::1"
        self.assertEqual("fd00::1", self.validate(c).hosts["backup01"].address)

    def test_unused_hosts(self):
        c = base_config()
        c["hosts"]["unused"] = dict(user="root", address="unused.example.com", private_ssh_key="/x")
        actual = self.validate(c)
        self.assertEqual(["backup01"], actual.used_hosts())
        self.assertEqual(["unused"], actual.unused_hosts())


class SshKeyTest(unittest.TestCase):

    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="syncdirector-config-test-")
        self.addCleanup(shutil.rmtree, self.tmp_dir, ignore_errors=True)

    def key_file(self, env_var_suffix: str) -> str:
        key = f"{TEST_ENV_VAR_PREFIX}_{env_var_suffix}"
        path = os.environ.get(key)
        if path is None:
            self.fail(f"env var {key} is not set; {SETUP_HINT}")
        if not os.path.isfile(path):
            self.fail(f"ssh key file {path} does not exist; {SETUP_HINT}")
        return path

    def write_file(self, name: str, content: str) -> str:
        path = os.path.join(self.tmp_dir, name)
        with open(path, "w") as fh:
            fh.write(content)
        return path

    def config_with_key(self, path: str) -> config.AppConfig:
        c = base_config()
        c["hosts"]["backup01"]["private_ssh_key"] = path
        return config.validate_config(c)

    def test_loads_a_key(self):
        for suffix in ("SSH_IDENTITY_FILE", "SSH_IDENTITY_FILE_RSA", "SSH_IDENTITY_FILE_ECDSA"):
            with self.subTest(msg=suffix):
                actual = self.config_with_key(self.key_file(suffix))
                actual.load_ssh_keys()
                self.assertIsNotNone(actual.ssh_key("backup01"))

    def test_load_failures(self):
        cases = {
            "public key": self.key_file("SSH_IDENTITY_FILE_PUB"),
            "encrypted key": self.key_file("SSH_IDENTITY_FILE_ENCRYPTED"),
            "junk": self.write_file("junk", "not a key\n"),
            "missing": os.path.join(self.tmp_dir, "missing"),
        }
        # root can read a mode 000 file.
        if os.geteuid() != 0:
            cases["unreadable"] = self.write_file("unreadable", "x")
            os.chmod(cases["unreadable"], 0)
        for name, path in cases.items():
            with self.subTest(msg=name):
                actual = self.config_with_key(path)
                with self.assertRaises(ConfigError) as cm:
                    actual.load_ssh_keys()
                self.assertIn(
                    f"hosts.backup01.private_ssh_key: cannot load private key {path}",
                    str(cm.exception),
                )

    def test_unused_entry_is_not_loaded(self):
        c = base_config()
        c["hosts"]["backup01"]["private_ssh_key"] = self.key_file("SSH_IDENTITY_FILE")
        c["hosts"]["unused"] = dict(
            user="root",
            address="unused.example.com",
            private_ssh_key=os.path.join(self.tmp_dir, "missing"),
        )
        actual = config.validate_config(c)
        actual.load_ssh_keys()
        with self.assertRaises(KeyError):
            actual.ssh_key("unused")

    def test_load_config(self):
        c = base_config()
        c["hosts"]["backup01"]["private_ssh_key"] = self.key_file("SSH_IDENTITY_FILE")
        path = self.write_file("syncdirector.yaml", yaml.dump(c))
        actual = config.load_config(path)
        self.assertIsNotNone(actual.ssh_key("backup01"))

    def test_load_config_unreadable_or_not_yaml(self):
        cases = {
            "missing": os.path.join(self.tmp_dir, "missing.yaml"),
            "not yaml": self.write_file("bad.yaml", "a: [\n"),
        }
        for name, path in cases.items():
            with self.subTest(msg=name):
                with self.assertRaises(ConfigError) as cm:
                    config.load_config(path)
                self.assertIn(f"cannot read config file {path}", str(cm.exception))


class EnvVarsTest(unittest.TestCase):

    CONFIG_PATH = "/etc/syncdirector/syncdirector.yaml"

    def env(self, **kwargs) -> Dict[str, str]:
        retval = {config.CONFIG_ENV_VAR_KEY: self.CONFIG_PATH}
        retval.update(kwargs)
        return retval

    def test_defaults(self):
        self.assertEqual(
            config.EnvSettings(
                config_path=self.CONFIG_PATH, dry_run=False, run_once=False, log_level="INFO"
            ),
            config.parse_env_vars(self.env()),
        )

    def test_valid_values(self):
        for value, expected in (("1", True), ("0", False)):
            with self.subTest(msg=f"flags {value}"):
                actual = config.parse_env_vars(
                    self.env(SYNCDIRECTOR_DRYRUN=value, SYNCDIRECTOR_RUNONCE=value)
                )
                self.assertEqual(expected, actual.dry_run)
                self.assertEqual(expected, actual.run_once)
        for value in ("debug", "Info", "WARNING", "error"):
            with self.subTest(msg=f"log level {value}"):
                actual = config.parse_env_vars(self.env(SYNCDIRECTOR_LOG_LEVEL=value))
                self.assertEqual(value.upper(), actual.log_level)

    def test_invalid(self):
        cases = {
            "config missing": ({}, config.CONFIG_ENV_VAR_KEY),
            "dryrun true": (self.env(SYNCDIRECTOR_DRYRUN="true"), config.DRYRUN_ENV_VAR_KEY),
            "dryrun empty": (self.env(SYNCDIRECTOR_DRYRUN=""), config.DRYRUN_ENV_VAR_KEY),
            "runonce yes": (self.env(SYNCDIRECTOR_RUNONCE="yes"), config.RUNONCE_ENV_VAR_KEY),
            "log level unknown": (
                self.env(SYNCDIRECTOR_LOG_LEVEL="TRACE"),
                config.LOG_LEVEL_ENV_VAR_KEY,
            ),
            "misspelled name": (self.env(SYNCDIRECTOR_DRY_RUN="1"), "SYNCDIRECTOR_DRY_RUN"),
            "rsyncdirector's log level name": (
                self.env(SYNCDIRECTOR_LOGLEVEL="INFO"),
                "SYNCDIRECTOR_LOGLEVEL",
            ),
        }
        for name, (env, expected) in cases.items():
            with self.subTest(msg=name):
                with self.assertRaises(ConfigError) as cm:
                    config.parse_env_vars(env)
                self.assertIn(expected, str(cm.exception))

    def test_prefix_is_matched_at_the_start(self):
        env = {
            config.CONFIG_ENV_VAR_KEY: "/x",
            "SYNCDIRECTORINTTEST_PARENT_DIR": "/y",
            "MY_SYNCDIRECTOR_X": "z",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            actual = EnvVars.get_env_vars(f"{config.ENV_VAR_PREFIX}_")
        self.assertEqual({config.CONFIG_ENV_VAR_KEY: "/x"}, actual)
