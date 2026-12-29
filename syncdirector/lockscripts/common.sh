# This software is released under the Revised BSD License.
# See LICENSE for details
#
# Copyright (c) 2019-2026, Ryan Chapin, https://www.ryanchapin.com
# All rights reserved.

set -u
trap '' HUP PIPE
# The lock's files are shared by every user in the lock directory's group, so they are made group
# writable whatever umask the caller's login (over SSH, sshd's and PAM's) leaves.
umask 002
MAGIC='syncdirector-lock 1'

# The first script to use a lock path creates the mutex file, in the exec. Held until the script
# exits. `command` stops a failed redirection on a special builtin (`exec`) from exiting the shell. A
# mutex path that is not a regular file, or that this user cannot write (or create), will not change
# until a person fixes it, so it is MUTEXNOTFILE or PERM rather than the retried MUTEX.
take_mutex() {
    if [ -e "$MUTEX" ]; then
        [ -f "$MUTEX" ] || { echo ERROR MUTEXNOTFILE; exit 0; }
        [ -w "$MUTEX" ] || { echo ERROR PERM; exit 0; }
    else
        [ -w "$(dirname "$MUTEX")" ] || { echo ERROR PERM; exit 0; }
    fi
    command exec 9>>"$MUTEX" || { echo ERROR MUTEX; exit 0; }
    flock -n 9 || { echo BUSY; exit 0; }
}

# On failure sets reason.
check_lock() {
    [ -f "$LOCK" ] || { reason=NOTFILE; return 1; }
    first=$(head -n 1 "$LOCK" 2>/dev/null) || { reason=READ; return 1; }
    case $first in
        "$MAGIC") ;;
        'syncdirector-lock '*) reason=VERSION; return 1 ;;
        *) reason=FOREIGN; return 1 ;;
    esac
}

# grep's exit codes: 0 ours, 1 not ours, 2 unreadable. A read error must not be taken as someone
# else's lock.
is_ours() {
    grep -qxF "token=$TOKEN" "$LOCK" 2>/dev/null
}
