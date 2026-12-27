# This software is released under the Revised BSD License.
# See LICENSE for details
#
# Copyright (c) 2019-2026, Ryan Chapin, https://www.ryanchapin.com
# All rights reserved.

import io
import logging
import re
import sys
from datetime import datetime
from typing import Any, Union

import structlog
from structlog.stdlib import BoundLogger

Logger = Union[BoundLogger, Any]


def add_timestamp(_logger, _method_name, event_dict):
    """
    Add ISO 8601 timestamp with timezone offset. to ensure that we are compatible with ELK stack
    timestamp formats.
    """
    event_dict["@timestamp"] = datetime.now().astimezone().isoformat()
    return event_dict


def get_logger(
    name: str,
    log_level: str,
    cache_logger: bool = True,
    force_reconfig: bool = False,
    const_kvs: dict[str, str] | None = None,
) -> Logger:
    if force_reconfig:
        structlog.reset_defaults()
        # Also clear handlers from the root logger so we don't duplicate them
        logging.getLogger().handlers.clear()

    # These run for BOTH the logger created here and third-party library logs.
    shared_processors = [
        structlog.contextvars.merge_contextvars,
        add_timestamp,
        structlog.processors.add_log_level,
        structlog.processors.CallsiteParameterAdder(
            {
                structlog.processors.CallsiteParameter.FILENAME,
                structlog.processors.CallsiteParameter.FUNC_NAME,
                structlog.processors.CallsiteParameter.LINENO,
            }
        ),
        structlog.processors.EventRenamer("message"),
        structlog.processors.dict_tracebacks,
    ]

    if const_kvs is not None:
        # Add processors to inject a set of constant key/value pairs.
        for k, v in const_kvs.items():
            shared_processors.append(
                lambda logger, method_name, event_dict, key=k, value=v: {**event_dict, key: value}
            )

    if not structlog.is_configured():
        structlog.configure(
            processors=shared_processors
            + [
                # Prepare the data for the final formatter
                structlog.stdlib.ProcessorFormatter.wrap_for_formatter
            ],
            logger_factory=structlog.stdlib.LoggerFactory(),
            wrapper_class=structlog.stdlib.BoundLogger,
            cache_logger_on_first_use=cache_logger,
        )

    # We create a Formatter that renders everything as JSON, regardless of how other libraries are
    # outputting logs.
    formatter = structlog.stdlib.ProcessorFormatter(
        processor=structlog.processors.JSONRenderer(),
        foreign_pre_chain=shared_processors,
    )

    # Hijack the root logger to ensure we remove any existing handlers.
    root_logger = logging.getLogger()
    if root_logger.hasHandlers():
        root_logger.handlers.clear()

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(formatter)
    root_logger.addHandler(handler)
    root_logger.setLevel(getattr(logging, log_level.upper()))

    return structlog.get_logger(name)


LINE_END = re.compile(r"[\r\n]")


class LogStreamer(io.TextIOBase):
    """A file-like object that logs each line written to it."""

    # A partial line this long is logged, so that output with no line end cannot grow the buffer
    # without limit.
    MAX_LINE = 64 * 1024

    def __init__(self, logger: Logger, component: str):
        self.logger = logger.bind(component=component)
        self.buffer = ""

    def write(self, message: str) -> int:
        # Sub-processes stream in chunks, not full lines, so we buffer until we see a line end. A
        # line also ends at \r, so that progress output is logged as it arrives.
        self.buffer += message
        lines = LINE_END.split(self.buffer)
        for line in lines[:-1]:
            self._log(line)
        rest = lines[-1]
        while len(rest) >= self.MAX_LINE:
            self._log(rest[: self.MAX_LINE])
            rest = rest[self.MAX_LINE :]
        self.buffer = rest
        return len(message)

    def flush(self):
        self._log(self.buffer)
        self.buffer = ""

    def _log(self, line: str) -> None:
        # Only trailing whitespace is stripped, so that a command's indentation is kept. Empty
        # lines are not logged, so \r\n logs one line.
        line = line.rstrip()
        if line:
            self.logger.info(line)

