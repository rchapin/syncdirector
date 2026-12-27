#!/bin/sh
# This software is released under the Revised BSD License.
# See LICENSE for details
#
# Copyright (c) 2019-2026, Ryan Chapin, https://www.ryanchapin.com
# All rights reserved.

# Renders each .dot in this directory to the .svg that the README embeds. Needs Graphviz's dot.
set -eu
cd "$(dirname "$0")"
for f in *.dot; do
    dot -Tsvg "$f" -o "${f%.dot}.svg"
done
