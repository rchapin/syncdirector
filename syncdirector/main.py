# This software is released under the Revised BSD License.
# See LICENSE for details
#
# Copyright (c) 2019-2026, Ryan Chapin, https://www.ryanchapin.com
# All rights reserved.

import sys

from syncdirector.lib import config, logging
from syncdirector.lib.envvars import EnvVars
from syncdirector.lib.syncdirector import SyncDirector

LOGGER_NAME = "syncdirector"


def get_logger(log_level: str):
    return logging.get_logger(
        name=LOGGER_NAME, log_level=log_level, const_kvs=dict(process="syncdirector")
    )


def run() -> int:
    try:
        env = config.parse_env_vars(EnvVars.get_env_vars(f"{config.ENV_VAR_PREFIX}_"))
    except config.ConfigError as e:
        get_logger("INFO").error("invalid env vars", error=str(e))
        return 1

    logger = get_logger(env.log_level)
    try:
        app_config = config.load_config(env.config_path)
    except config.ConfigError as e:
        logger.error("invalid config", config_path=env.config_path, error=str(e))
        return 1

    return SyncDirector(logger, env, app_config).run()


def main():
    sys.exit(run())


if __name__ == "__main__":
    main()
