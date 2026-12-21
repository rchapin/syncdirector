# This software is released under the Revised BSD License.
# See LICENSE for details
#
# Copyright (c) 2019, Ryan Chapin, https//:www.ryanchapin.com
# All rights reserved.

import signal
import time
from functools import partial
from types import FrameType

from syncdirector.lib import config, logging
from syncdirector.lib.envvars import EnvVars
from syncdirector.lib.logging import Logger
from syncdirector.lib.syncdirector import SyncDirector


def signal_handler(
    logger: Logger, syncdirector: SyncDirector, signal_number: int, _frame: FrameType | None
) -> None:
    if signal_number == signal.SIGHUP:
        logger.info("Executing run_once job after catching signal", signal_number=signal_number)
        syncdirector.schedule_runonce_job()
    else:
        logger.info("Shutting down after catching signal", signal_number=signal_number)
        syncdirector.shutdown()


def main():
    env_vars = EnvVars.get_env_vars(config.ENV_VAR_PREFIX)
    log_level = env_vars[config.ENV_VAR_LOGLEVEL] if config.ENV_VAR_LOGLEVEL in env_vars else "INFO"
    logger = logging.get_logger(
        name="syncdirector",
        log_level=log_level,
        const_kvs=dict(process="syncdirector"),
    )

    try:
        syncdirector = SyncDirector(logger, env_vars)

        # Register signal handlers to properly shutdown the application.
        handler = partial(signal_handler, logger, syncdirector)
        signal.signal(signal.SIGTERM, handler)
        signal.signal(signal.SIGINT, handler)
        signal.signal(signal.SIGHUP, handler)

        syncdirector.start()

        while not syncdirector.is_shutdown():
            time.sleep(0.5)

    except Exception as e:
        # TODO: add a stat
        logger.exception("exception from main", exception=e)

    if syncdirector:
        syncdirector.join(timeout=5.0)
    logger.info("Exiting main")


if __name__ == "__main__":
    main()
