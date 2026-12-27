# This software is released under the Revised BSD License.
# See LICENSE for details
#
# Copyright (c) 2019-2026, Ryan Chapin, https://www.ryanchapin.com
# All rights reserved.

# Args: LOCK TOKEN CONTENTS
LOCK=$1 TOKEN=$2 CONTENTS=$3
MUTEX="$LOCK.mutex"

[ -d "$(dirname "$LOCK")" ] || { echo ERROR NOPARENT; exit 0; }
take_mutex

if [ -e "$LOCK" ]; then
    check_lock || { echo "ERROR $reason"; exit 0; }
    is_ours; rc=$?
    [ "$rc" -le 1 ] || { echo ERROR READ; exit 0; }
    if [ "$rc" -eq 1 ]; then
        cat "$LOCK"
        echo HELD
        exit 0
    fi
fi
[ ! -e "$LOCK.tmp" ] || [ -f "$LOCK.tmp" ] || { echo ERROR TMPNOTFILE; exit 0; }
if printf '%s\n' "$CONTENTS" > "$LOCK.tmp" && sync "$LOCK.tmp" && mv -f "$LOCK.tmp" "$LOCK" && sync "$LOCK" "$(dirname "$LOCK")"; then
    echo ACQUIRED
else
    echo ERROR WRITE
fi
