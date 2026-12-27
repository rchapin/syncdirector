# This software is released under the Revised BSD License.
# See LICENSE for details
#
# Copyright (c) 2019-2026, Ryan Chapin, https://www.ryanchapin.com
# All rights reserved.

# Args: LOCK TOKEN
LOCK=$1 TOKEN=$2
MUTEX="$LOCK.mutex"

take_mutex
[ -e "$LOCK" ] || { echo ABSENT; exit 0; }
[ -f "$LOCK" ] || { echo ERROR NOTFILE; exit 0; }
is_ours; rc=$?
case $rc in
    0) if rm -f "$LOCK"; then echo RELEASED; else echo ERROR RM; fi ;;
    1) echo NOTOURS ;;
    *) echo ERROR READ ;;
esac
