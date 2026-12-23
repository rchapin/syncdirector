# This software is released under the Revised BSD License.
# See LICENSE for details
#
# Copyright (c) 2019, Ryan Chapin, https//:www.ryanchapin.com
# All rights reserved.

import string
import subprocess
from typing import Tuple


class Utils(object):

    _PUNCT_MAP = {char: "_" for char in string.punctuation}
    _WHITESPACE_MAP = {char: "-" for char in string.whitespace}

    # Merge mappings and create the official translation table
    TRANS_TABLE = str.maketrans({**_PUNCT_MAP, **_WHITESPACE_MAP})

    @staticmethod
    def remove_whitespace_and_special_chars(input: str) -> str:
        return input.translate(Utils.TRANS_TABLE)

    @staticmethod
    def run_bash_cmd(cmd: str, timeout_seconds: int | None = None) -> Tuple[int, str, str]:
        result = subprocess.run(
            cmd, shell=True, timeout=timeout_seconds, capture_output=True, executable="/bin/bash"
        )

        stdout = result.stdout.decode("utf-8", errors="replace").strip()
        stderr = result.stderr.decode("utf-8", errors="replace").strip()
        return result.returncode, stdout, stderr
