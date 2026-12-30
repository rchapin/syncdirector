# This software is released under the Revised BSD License.
# See LICENSE for details
#
# Copyright (c) 2019-2026, Ryan Chapin, https://www.ryanchapin.com
# All rights reserved.

import posixpath
from dataclasses import dataclass
from datetime import tzinfo
from typing import Annotated, Any, Dict, List, Literal, Mapping, Optional, Tuple, Union

import paramiko
import yaml
from apscheduler.triggers.cron import CronTrigger
from apscheduler.util import astimezone
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    ValidationError,
    field_validator,
    model_validator,
)

ENV_VAR_PREFIX = "SYNCDIRECTOR"
ENV_VAR_CONFIG = "CONFIG"
ENV_VAR_DRYRUN = "DRYRUN"
ENV_VAR_RUNONCE = "RUNONCE"

CONFIG_ENV_VAR_KEY = f"{ENV_VAR_PREFIX}_{ENV_VAR_CONFIG}"
DRYRUN_ENV_VAR_KEY = f"{ENV_VAR_PREFIX}_{ENV_VAR_DRYRUN}"
RUNONCE_ENV_VAR_KEY = f"{ENV_VAR_PREFIX}_{ENV_VAR_RUNONCE}"
LOG_LEVEL_ENV_VAR_KEY = f"{ENV_VAR_PREFIX}_LOG_LEVEL"

LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")


class ConfigError(Exception):
    """
    An invalid env var or config. The message names the env var, or the config field or entry.
    """


@dataclass(frozen=True)
class EnvSettings:
    config_path: str
    dry_run: bool
    run_once: bool
    log_level: str


def parse_env_vars(env_vars: Mapping[str, str]) -> EnvSettings:
    """
    Parses the SYNCDIRECTOR_* env vars. Raises ConfigError for an unknown name or a value that is
    not one of those allowed, so that a misspelled name or a value such as `true` cannot silently
    turn a dry-run into a real run.
    """
    known = (CONFIG_ENV_VAR_KEY, DRYRUN_ENV_VAR_KEY, RUNONCE_ENV_VAR_KEY, LOG_LEVEL_ENV_VAR_KEY)
    unknown = sorted(k for k in env_vars if k not in known)
    if unknown:
        raise ConfigError(f"unknown env var(s): {', '.join(unknown)}")

    def flag(key: str) -> bool:
        value = env_vars.get(key, "0")
        if value not in ("0", "1"):
            raise ConfigError(f"{key} must be 1 or 0, or unset; got {value!r}")
        return value == "1"

    log_level = env_vars.get(LOG_LEVEL_ENV_VAR_KEY, "INFO").upper()
    if log_level not in LOG_LEVELS:
        raise ConfigError(
            f"{LOG_LEVEL_ENV_VAR_KEY} must be one of {', '.join(LOG_LEVELS)}; "
            f"got {env_vars[LOG_LEVEL_ENV_VAR_KEY]!r}"
        )

    if CONFIG_ENV_VAR_KEY not in env_vars:
        raise ConfigError(f"{CONFIG_ENV_VAR_KEY} is required")

    return EnvSettings(
        config_path=env_vars[CONFIG_ENV_VAR_KEY],
        dry_run=flag(DRYRUN_ENV_VAR_KEY),
        run_once=flag(RUNONCE_ENV_VAR_KEY),
        log_level=log_level,
    )


Id = Annotated[str, Field(pattern=r"^[A-Za-z0-9_.-]+$")]
Port = Annotated[int, Field(ge=1, le=65535)]
Seconds = Annotated[int, Field(ge=1)]

RESERVED_LOCK_SUFFIXES = (".mutex", ".tmp")


class _Model(BaseModel):
    # strict so that, e.g., `acquire_timeout: true` or `"60"` is an error rather than coerced.
    model_config = ConfigDict(extra="forbid", strict=True)


class MetricsConfig(_Model):
    addr: str = "0.0.0.0"
    port: Port = 9090
    linger: Annotated[int, Field(ge=0)] = 0


def check_host_name(v: str) -> str:
    """The rules for a hosts entry's address, which local_host must also follow to match one."""
    # OpenSSH lowercases the name it writes to known_hosts and Paramiko matches the name
    # exactly as given, so a mixed-case address would fail its host key check on every attempt.
    if v != v.lower():
        raise ValueError(f"must be lowercase; got {v!r}")
    # Fabric parses `user@` and `:port` out of the host and raises when user and port are also
    # passed, as they always are, so such an address would fail every attempt. Two or more
    # colons are an IPv6 address, which Fabric does not parse for a port.
    if not v or "@" in v or v.count(":") == 1 or any(c.isspace() for c in v):
        raise ValueError(f"must be a bare host name or IP address; got {v!r}")
    return v


class HostConfig(_Model):
    # Fabric falls back to the local login name for an empty user.
    user: Annotated[str, Field(min_length=1)]
    address: str
    port: Port = 22
    private_ssh_key: str

    @field_validator("address")
    @classmethod
    def address_is_valid(cls, v: str) -> str:
        return check_host_name(v)


class _LockBase(_Model):
    path: str
    acquire_wait_time: Seconds
    acquire_timeout: Seconds
    release_wait_time: Seconds
    release_timeout: Seconds

    @field_validator("path")
    @classmethod
    def path_is_valid(cls, v: str) -> str:
        if "'" in v:
            raise ValueError(f"must not contain ': {v!r}")
        if not v.startswith("/"):
            raise ValueError(f"must be absolute: {v!r}")
        if v == "/":
            raise ValueError("must not be /")
        # normpath keeps a leading //.
        if posixpath.normpath(v) != v or v.startswith("//"):
            raise ValueError(f"must be normalized (no trailing /, //, ., or ..): {v!r}")
        if v.endswith(RESERVED_LOCK_SUFFIXES):
            raise ValueError(
                f"basename must not end in {' or '.join(RESERVED_LOCK_SUFFIXES)}: {v!r}"
            )
        return v


class LocalLock(_LockBase):
    type: Literal["local"]


class RemoteLock(_LockBase):
    type: Literal["remote"]
    host: str


Lock = Annotated[Union[LocalLock, RemoteLock], Field(discriminator="type")]


class ActionConfig(_Model):
    id: Id
    command: str


class JobConfig(_Model):
    id: Id
    locks: Annotated[List[Lock], Field(min_length=1)]
    actions: Annotated[List[ActionConfig], Field(min_length=1)]

    @model_validator(mode="after")
    def action_ids_are_unique(self) -> "JobConfig":
        seen = set()
        for i, action in enumerate(self.actions):
            if action.id in seen:
                raise ValueError(f"actions.{i}.id: duplicate action id {action.id!r}")
            seen.add(action.id)
        return self


class AppConfig(_Model):
    instance_id: Id
    local_host: str
    cron_schedule: str
    timezone: Optional[str] = None
    pid_file_dir: str = "/etc/syncdirector"
    shutdown_timeout: Seconds = 60
    kill_grace: Seconds = 10
    metrics: MetricsConfig = Field(default_factory=MetricsConfig)
    hosts: Dict[str, HostConfig] = Field(default_factory=dict)
    jobs: Annotated[List[JobConfig], Field(min_length=1)]

    _ssh_keys: Dict[str, paramiko.PKey] = PrivateAttr(default_factory=dict)

    @field_validator("cron_schedule")
    @classmethod
    def cron_schedule_is_valid(cls, v: str) -> str:
        try:
            CronTrigger.from_crontab(v)
        except ValueError as e:
            raise ValueError(f"invalid crontab expression {v!r}: {e}") from e
        return v

    @field_validator("timezone")
    @classmethod
    def timezone_is_valid(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return v
        # Resolved as the scheduler resolves it, so that only names it accepts pass.
        try:
            astimezone(v)
        except Exception as e:
            raise ValueError(f"unknown timezone {v!r}") from e
        return v

    def tz(self) -> Optional[tzinfo]:
        """The schedule's timezone, or None for the host's."""
        return astimezone(self.timezone) if self.timezone is not None else None

    @model_validator(mode="after")
    def kill_grace_is_capped(self) -> "AppConfig":
        # Leaves the job time to release its locks after KILL and before the shutdown cap.
        if self.kill_grace * 2 > self.shutdown_timeout:
            raise ValueError(
                f"kill_grace: must be at most half of shutdown_timeout ({self.shutdown_timeout}s)"
            )
        return self

    @field_validator("local_host")
    @classmethod
    def local_host_is_valid(cls, v: str) -> str:
        return check_host_name(v)

    @model_validator(mode="after")
    def check_jobs_and_locks(self) -> "AppConfig":
        job_ids = set()
        # Every lock key in the config, with where it is, for the nesting check.
        keys: List[Tuple[Tuple[str, str], str]] = []
        for i, job in enumerate(self.jobs):
            if job.id in job_ids:
                raise ValueError(f"jobs.{i}.id: duplicate job id {job.id!r}")
            job_ids.add(job.id)

            job_keys = set()
            for j, lock in enumerate(job.locks):
                where = f"jobs.{i}.locks.{j}"
                if isinstance(lock, RemoteLock) and lock.host not in self.hosts:
                    raise ValueError(f"{where}.host: names no entry in hosts: {lock.host!r}")
                key = self.lock_key(lock)
                # Two locks tied in the acquisition order could be ordered differently on another
                # instance.
                if key in job_keys:
                    raise ValueError(
                        f"{where}: another lock in the job has the same lock host and path: {key}"
                    )
                job_keys.add(key)
                keys.append((key, where))

        for (host, path), where in keys:
            for (other_host, other_path), other_where in keys:
                if host == other_host and path.startswith(other_path + "/"):
                    raise ValueError(
                        f"{where}.path: nested under the lock path at {other_where}: {path!r}"
                    )
        return self

    def lock_key(self, lock: Lock) -> Tuple[str, str]:
        """(lock host, path): what a lock is known by across instances."""
        if isinstance(lock, RemoteLock):
            return self.hosts[lock.host].address, lock.path
        return self.local_host, lock.path

    def used_hosts(self) -> List[str]:
        """The names of the hosts entries that a lock refers to, in hosts order."""
        referenced = {
            lock.host for job in self.jobs for lock in job.locks if isinstance(lock, RemoteLock)
        }
        return [name for name in self.hosts if name in referenced]

    def unused_hosts(self) -> List[str]:
        used = self.used_hosts()
        return [name for name in self.hosts if name not in used]

    def ssh_key(self, host_name: str) -> paramiko.PKey:
        return self._ssh_keys[host_name]

    def load_ssh_keys(self) -> None:
        """
        Loads the private_ssh_key of each hosts entry that a lock refers to. Unused entries are not
        loaded, so that commenting out a job does not stop the instance from starting.
        """
        for name in self.used_hosts():
            path = self.hosts[name].private_ssh_key
            try:
                # Paramiko raises TypeError for an encrypted key and ValueError for a public key
                # or junk.
                self._ssh_keys[name] = paramiko.PKey.from_path(path)
            except Exception as e:
                raise ConfigError(
                    f"hosts.{name}.private_ssh_key: cannot load private key {path}: "
                    f"{type(e).__name__}: {e}"
                ) from e


def validate_config(data: Any) -> AppConfig:
    """
    Validates a parsed config against the schema. Raises ConfigError naming each invalid field.
    """
    try:
        return AppConfig.model_validate(data)
    except ValidationError as e:
        lines = []
        for error in e.errors():
            loc = ".".join(str(part) for part in error["loc"])
            lines.append(f"{loc}: {error['msg']}" if loc else error["msg"])
        raise ConfigError("invalid config:\n" + "\n".join(lines)) from e


def load_config(path: str) -> AppConfig:
    """Reads, validates, and loads the SSH keys of the config file at path."""
    try:
        with open(path, "r") as fh:
            data = yaml.safe_load(fh)
    except (OSError, yaml.YAMLError) as e:
        raise ConfigError(f"cannot read config file {path}: {e}") from e
    config = validate_config(data)
    config.load_ssh_keys()
    return config
