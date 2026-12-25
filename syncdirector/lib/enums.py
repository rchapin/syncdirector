# This software is released under the Revised BSD License.
# See LICENSE for details
#
# Copyright (c) 2019-2026, Ryan Chapin, https://www.ryanchapin.com
# All rights reserved.

from enum import Enum


class JobOutcome(Enum):
    """The outcome label of jobs_total."""

    SUCCEEDED = "succeeded"
    ACTION_FAILED = "action_failed"
    LOCK_TIMEOUT = "lock_timeout"
    ACQUIRE_ERROR = "acquire_error"
    EXCEPTION = "exception"
    SHUTDOWN = "shutdown"
    # Overrides the others: it is the one that needs a person.
    LOCK_LEFT = "lock_left"
