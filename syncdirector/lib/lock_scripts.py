# This software is released under the Revised BSD License.
# See LICENSE for details
#
# Copyright (c) 2019-2026, Ryan Chapin, https://www.ryanchapin.com
# All rights reserved.

from dataclasses import dataclass
from importlib import resources
from typing import List


def _read(name: str) -> str:
    return resources.files("syncdirector").joinpath("lockscripts", name).read_text()


_COMMON = _read("common.sh")
ACQUIRE = _COMMON + _read("acquire.sh")
RELEASE = _COMMON + _read("release.sh")

MAGIC = "syncdirector-lock 1"


def acquire_argv(path: str, token: str, contents: str) -> List[str]:
    # Values are passed as positional arguments, never interpolated into the script.
    return ["sh", "-c", ACQUIRE, "sh", path, token, contents]


def release_argv(path: str, token: str) -> List[str]:
    return ["sh", "-c", RELEASE, "sh", path, token]


@dataclass(frozen=True)
class LockFileContents:
    token: str
    instance_id: str
    job_id: str
    hostname: str
    pid: int
    acquired_at: str
    mode: str

    def render(self) -> str:
        """
        The lock file contents. The scripts read the key=value lines with `grep -x`, so a value
        with a line break would be read as another line; ValueError is raised for one.
        """
        lines = [MAGIC]
        for key in ("token", "instance_id", "job_id", "hostname", "pid", "acquired_at", "mode"):
            value = str(getattr(self, key))
            if "\n" in value or "\r" in value:
                raise ValueError(f"lock file value must not contain a line break: {key}={value!r}")
            lines.append(f"{key}={value}")
        return "\n".join(lines)
