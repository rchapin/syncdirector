# This software is released under the Revised BSD License.
# See LICENSE for details
#
# Copyright (c) 2019-2026, Ryan Chapin, https://www.ryanchapin.com
# All rights reserved.

import unittest
from typing import List

import structlog
from structlog.testing import capture_logs

from syncdirector.lib.logging import LogStreamer


class LogStreamerTest(unittest.TestCase):

    def lines(self, *writes: str) -> List[str]:
        with capture_logs() as logs:
            streamer = LogStreamer(structlog.get_logger("streamer-test"), "stdout")
            for w in writes:
                streamer.write(w)
            streamer.flush()
        return [e["event"] for e in logs]

    def test_line_splitting(self):
        self.assertEqual(["10%", "20%", "done"], self.lines("10%\r20%\r", "done\n"))
        self.assertEqual(["a", "b"], self.lines("a\r\nb\r\n"))
        self.assertEqual(["  indented", "partial"], self.lines("  indented  \n", "part", "ial"))
        self.assertEqual([], self.lines("\n\n \r\n"))

    def test_long_line_is_logged_in_pieces(self):
        max_line = LogStreamer.MAX_LINE
        actual = self.lines("x" * (max_line * 2 + 10))
        self.assertEqual([max_line, max_line, 10], [len(line) for line in actual])
