# This software is released under the Revised BSD License.
# See LICENSE for details
#
# Copyright (c) 2019-2026, Ryan Chapin, https://www.ryanchapin.com
# All rights reserved.

import os
from typing import Dict


class EnvVars(object):

    @staticmethod
    def get_env_vars(prefix: str) -> Dict:
        retval = {}
        for k, v in os.environ.items():
            if k.startswith(prefix):
                retval[k] = v
        return retval
