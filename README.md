# SyncDirector

Run scheduled jobs of arbitrary local commands on multiple hosts, coordinated with locks so that only one instance mutates shared data at a time.

## Overview

`syncdirector` runs jobs on a `cron` schedule. A job is a list of locks and a list of actions: it acquires every lock, runs its actions one at a time, and then releases its locks. A lock is a file on the local host or on a remote host reached over SSH, and every instance that names the same lock waits for the others, so jobs on different hosts that touch the same data do not run at the same time (see [Guarantees and limits](#guarantees-and-limits)).

For example: every night `syncdirector` on `laptop01` backs up its data to `backup01`, in the same physical location. Every week an instance on `backup01` syncs all of its data to `backup-remote`, at another site. Both jobs list the same lock on `backup01`. If the weekly job holds it when the nightly job starts, the nightly job waits, retrying, until the lock is released or its timeout is reached; it then takes the lock in the same step, so no third instance can slip in between.

- An action is a `local_command`: a single string run by `bash -c` on the instance host. `rsync`, database dumps, and any other command are all just commands. A command that works on another host does so itself (e.g. `ssh`, `rsync`).
- SSH is used only for remote locks, through [Fabric](https://www.fabfile.org/) and [Paramiko](https://www.paramiko.org/). Lock hosts are reached only with the connection details in the config; see [Preparing SSH access to a lock host](#preparing-ssh-access-to-a-lock-host).
- On a lock host, every lock operation runs under an exclusive `flock`, so checking a lock and taking it happen in one step.
- `syncdirector` never removes another run's lock. A lock left behind, for example by a crashed instance, waits for a person; see [Clearing an abandoned lock](#clearing-an-abandoned-lock).

`syncdirector` runs as a `systemd` service via a template unit file, so that several instances can run on one host; see [systemd](#systemd).

See the annotated [example config file](syncdirector/resources/syncdirector.yaml) for how to configure an instance. Its comments state the config's rules.

Coming from `rsyncdirector`? See [Migrating from rsyncdirector](#migrating-from-rsyncdirector).

## Key Concepts

| Term | Meaning |
|---|---|
| instance | One running `syncdirector` process, named by `instance_id`. |
| instance host | The host an instance runs on. |
| tick | One scheduled execution, from the cron schedule, a `SIGHUP`, or run-once, in which an instance runs every job once, serially, in config order. A failed or skipped job does not stop the next. |
| job | A configured list of locks and actions, named by its `id`. |
| run | One execution of one job, from `job start` to `job end` in the log. |
| token | A random id made once per run and written into each lock file the run holds. It is what makes a lock ours. |
| action | One `local_command` in a job, run on the instance host. The first failure aborts the rest of the job. |
| lock | A `path` on a lock host: the local host (`type: local`) or a host in `hosts` (`type: remote`). |
| lock host | The host where a lock's files live. |
| lock key | (lock host, `path`): what a lock is known by across instances, and the order locks are acquired in. See [Multiple locks per job](#multiple-locks-per-job). |
| lock file | The file at `path`. Present while the lock is held; absent otherwise. |
| mutex file | The file at `path.mutex`. The `flock` target; created by the first lock operation and never removed. |
| holder | The run whose token is in the lock file. |
| waiter | A run trying to acquire a lock that another run holds. |
| abandoned lock | A lock file whose run has ended without releasing it. Only a person clears it. |
| unknown outcome | An action not known to have stopped: its process group still has members after it was killed, or the kill could not be completed. The job leaves its locks for a person. |

## Configuration

The config file is YAML. The annotated config below is a complete, representative example; its comments state each key's default and rules. The same file is in the repo as [syncdirector/resources/syncdirector.yaml](syncdirector/resources/syncdirector.yaml).

```yaml
# Required; matches [A-Za-z0-9_.-]+. Used in the pid file name, as a metrics label, and in each # lock file. On one host the pid file prevents two instances with the same id; keeping it unique # across hosts is the operator's responsibility.
instance_id: nightly-a

# Required. This host's FQDN, in lowercase, with no `user@` or `:port`, written the same as every # other instance's config writes this host's address: it is the lock host of each local lock (see # "Multiple locks per job"), and the hostname in each lock file.  local_host: inst01.example.com

# Required. APScheduler's crontab syntax, which differs from standard cron: day-of-week 0-6 is
# Monday to Sunday (names such as `sun` avoid confusion), and if both day-of-month and day-of-week
# are given, both must match. Each tick runs every job once, serially, in config order. Jobs that
# need different schedules go in separate instances.
cron_schedule: "0 2 * * *"

# Optional; default /etc/syncdirector. Holds syncdirector-<instance_id>.pid.
pid_file_dir: /etc/syncdirector

# Optional; default 10. Seconds between TERM and KILL when killing an action's process group. At most
# half of shutdown_timeout (see "Shutdown").
kill_grace: 10

# Optional; defaults as shown. Each instance on a host needs its own port: an instance whose port
# is already in use exits non-zero at start-up. linger is the seconds the metrics server keeps
# serving after a run ends at shutdown or in run-once mode, so that a scrape can collect the final
# counts; set it to at least the scrape interval (see "Shutdown").
metrics:
  addr: 0.0.0.0
  port: 9090
  linger: 30

# Connection details for each remote lock host, referenced by name from a lock's host. Used only
# for locks: ~/.ssh/config, the SSH agent, and the default ~/.ssh/id_* keys are not used, so
# everything about a host comes from here, and commands that run ssh themselves do not use these
# entries. Host keys are checked against the service user's ~/.ssh/known_hosts, and unknown host
# keys are rejected: see the README's "Preparing SSH access to a lock host". A lock host must be
# reachable directly; jump hosts are not supported. An entry that no lock refers to is
# allowed and logged as a warning at start-up.
hosts:
  backup01:
    # Required.
    user: root
    # Required. The host's FQDN, in lowercase, with no `user@` or `:port`, written the same in
    # every instance's config and as that host's own local_host: it is part of the lock key (see
    # "Multiple locks per job").
    address: backup01.example.com
    # Optional; default 22.
    port: 22000
    # Required. Must be a readable, unencrypted private key; loaded once at start-up if a lock
    # refers to this entry.
    private_ssh_key: /path/to/key

jobs:
    # Required; matches [A-Za-z0-9_.-]+ and is unique within the config. A metrics label, a log
    # field, and written to each lock file.
  - id: nightly
    # Required, at least one. The locks the job acquires before its first action and releases
    # after its last. The order listed here has no effect: locks are acquired in order of lock
    # host and path (see "Multiple locks per job"). Every key of a lock is required; the four
    # timing keys are whole numbers of seconds, at least 1.
    locks:
        # local (on the instance host) or remote (on a host in hosts).
      - type: remote
        # Only for remote; not allowed for local. Names an entry in hosts.
        host: backup01
        # Absolute and normalized (no trailing /, //, ., or ..), not /, and no '. The basename must
        # not end in .mutex or .tmp, and the parent directory must already exist. Not nested
        # under another lock path on the same lock host in this config, and no two locks in the job have the same lock
        # host and path. Every instance must refer to a given lock by the same lock host and path
        # (see "Multiple locks per job").
        path: /var/lib/syncdirector/locks/backup01
        # Seconds between acquire attempts (jittered; see "Acquire").
        acquire_wait_time: 60
        # Seconds to wait for this lock before skipping the job. Per lock, so a job with N locks can
        # wait N x acquire_timeout.
        acquire_timeout: 3600
        # Seconds between release attempts (jittered; see "Release").
        release_wait_time: 10
        # Seconds to keep trying to release this lock before leaving it for a person. Counted from
        # the first release attempt, however long the actions ran.
        release_timeout: 300
      - type: local
        path: /var/lib/syncdirector/locks/nightly-a-db
        acquire_wait_time: 30
        acquire_timeout: 600
        release_wait_time: 5
        release_timeout: 60
    # Required, at least one. Run one at a time on the instance host; the first failure aborts the
    # rest.
    actions:
        # Required; matches [A-Za-z0-9_.-]+ and is unique within the job.
      - id: dump-db
        # Required. Run with bash -c in its own process group; succeeds if and only if it exits 0
        # (see "Local commands" and "Writing local commands"). A command that works on another
        # host does so itself, using the service user's own SSH setup.
        local_command: pg_dump -f /var/tmp/db.sql mydb && gzip -f /var/tmp/db.sql
      - id: sync-dump
        local_command: rsync -av /var/tmp/db.sql.gz root@backup01.example.com:/backups/
      - id: notify
        local_command: /usr/local/bin/notify-done
```

The config is validated at start-up, and an invalid config exits non-zero naming each error, e.g. `jobs.0.locks.1.remote.host: Field required`. A mistyped key is an error, not ignored. The rules that cannot be checked from the config alone are detected when used (a lock path whose parent directory does not exist, at the first acquire; a metrics port in use, at start-up) or are the operator's (the same `address` and `path` in every instance; see [Multiple locks per job](#multiple-locks-per-job)).

Everything that changes how a single process runs is set with environment variables:

| Variable | Values | Default |
|---|---|---|
| `SYNCDIRECTOR_CONFIG` | Path to the config file | Required |
| `SYNCDIRECTOR_RUNONCE` | `1` runs one tick and exits; `0` runs on the cron schedule | `0` |
| `SYNCDIRECTOR_DRYRUN` | `1` runs a dry-run (see [Dry-run](#dry-run)); `0` does not | `0` |
| `SYNCDIRECTOR_LOG_LEVEL` | `DEBUG`, `INFO`, `WARNING`, or `ERROR`, in any case | `INFO` |

Any other value, or any other variable starting with `SYNCDIRECTOR_`, exits non-zero naming it, so that a value such as `true` or a misspelled name cannot silently turn a dry-run into a real run.

## Locks

A job lists the locks it must hold before running its actions. Waiting for a lock and taking it are one step: there is no separate check.

### Acquire

Each attempt runs a small POSIX `sh` script on the lock host, under the lock's mutex:

- No lock file: the script writes one holding this run's token and reports `ACQUIRED`.
- A lock file holding this run's token: an earlier attempt succeeded and its result was lost, so this one reports `ACQUIRED` too.
- A lock file holding another run's token: the script changes nothing and reports `HELD` with the holder's lock file contents.

A held lock, a busy mutex, and transient errors (a dropped connection, a timeout) are retried every `acquire_wait_time` seconds, jittered by 10% so that waiters do not all retry at once, until the lock's `acquire_timeout`. The job is then skipped, and the error log names the holder. Errors that usually need a person, such as a lock path whose parent directory does not exist, a permissions error, a file at the path that is not a syncdirector lock, an unknown host key, or a refused login, skip the job at once. Either way, the job releases the locks it already holds, and the next tick tries again.

A lock file holds:

```
syncdirector-lock 1
token=<uuid4>
instance_id=...
job_id=...
hostname=...
pid=1234
acquired_at=2026-12-20T14:03:07-05:00
mode=run
```

`token` decides ownership; the rest is for logs and for a person. `hostname` is the holder's `local_host`; `pid` is its `syncdirector` process; `acquired_at` is the instance host's local time; `mode` is `run` or `dry-run`.

The scripts never replace or remove a file they cannot identify as a syncdirector lock, so a mistyped `path` that names some other file fails the job and leaves the file untouched.

### Release

After the last action, or when the job stops early, the job releases each lock it acquired: the script removes the lock file only if it still holds this run's token. A busy mutex, a lock file that cannot be read or removed, a refused login, and transient errors are retried every `release_wait_time` seconds until `release_timeout`. An error that needs a person, such as a mutex file that cannot be written, a lock path that is not a regular file, or a changed host key, gives up at once. A release that gives up leaves the lock, still holding the token, for a person.

The job releases its locks only once it knows that every action it started has stopped. If an action's outcome is unknown, its locks are left for a person, since releasing them would let another instance run alongside it.

### Multiple locks per job

> **The order in which a job lists its locks has no effect.** Locks are acquired in order of their lock key, (lock host, `path`), so that jobs on different instances that list the same locks in a different order cannot deadlock.
>
> **Every instance must refer to a given lock by the same lock host and `path`.** Write each host the same way everywhere, as its FQDN in lowercase: as `local_host` in the config of each instance that runs on it, and as `address` in each `hosts` entry for it. A host written as its short name in one config and as its FQDN or an IP address in another gives the same lock two keys, and the two instances no longer exclude each other. syncdirector does not check this.
>
> **While a job waits for a lock, it holds the locks before it in lock key order.** Those locks stay unavailable to every other job, on any instance, for up to the job's `acquire_timeout` on the lock it is waiting for. Size the `acquire_timeout` of jobs that share a lock with a multi-lock job to allow for this.

If any lock times out, the locks already held are released and the job is skipped. `acquire_timeout` is per lock, so a job with N locks can wait N × `acquire_timeout`.

### Guarantees and limits

Mutual exclusion between `syncdirector` instances holds unless a person removes a lock file while its holder is running, or a lock path breaks the rules in [Don't do this](#dont-do-this). A lock tells other instances to wait; it does not stop anything else from touching the shared data. What a command does beyond its own process group is the operator's (see [Writing local commands](#writing-local-commands)).

Every abandoned lock needs a person. The causes include an instance killed with `SIGKILL` or by the OOM killer, a reboot or power loss of the instance host, a second `SIGTERM`, the shutdown timeout, a release that gave up, an unknown outcome, and an acquire whose result was lost or that reported `ERROR WRITE`. Until a person clears it, every waiter waits its full `acquire_timeout` and is skipped.

## Lock host requirements

- `flock` from util-linux, and a POSIX `sh`. Lock hosts do not need bash.
- A `sync` that accepts file arguments (GNU coreutils 8.24 or later, or a busybox whose `sync` takes `[FILE]...`), so that acquiring a lock flushes only the lock file and its directory.
- Reachable over SSH directly from every instance host, at the `hosts` entry's `address` and `port`. `~/.ssh/config` is not read, so a lock host that can only be reached through a jump host or bastion (`ProxyJump`, `ProxyCommand`) is not supported.
- Prepared for SSH from every instance host that uses it (see [Preparing SSH access to a lock host](#preparing-ssh-access-to-a-lock-host)).
- The lock path's parent directory already exists. It is never created, so that a mistyped path is an error rather than a lock no other instance will ever see.
- Every instance that uses a lock, local or remote, accesses its files as the same unix user: a remote instance as its `hosts` entry's `user`, and a local instance as the user `syncdirector` runs as on the lock host. Every instance must be able to open the mutex file for writing. The lock files are created under the user's default umask, so with a typical umask of `022` a second user cannot write the mutex file and every one of its jobs fails with `ERROR PERM`. With a sticky-bit parent directory only the user who owns a lock file can replace or remove it.

### Don't do this

`syncdirector` does not check the filesystem a lock path is on, which user a command runs as, or how it is itself started.

- Don't put a lock path on a network or FUSE filesystem (NFS, SMB, sshfs): `flock` may not hold between clients there, which breaks mutual exclusion.
- Don't put a lock path on tmpfs or ramfs (e.g. `/run`, `/tmp` on some systems): a reboot of the lock host deletes held locks.
- Don't remove a mutex file (`path.mutex`). A new mutex file is a different `flock` target from the one a running lock operation holds, so removing it while any instance may run breaks mutual exclusion.
- Don't put a symlink at a lock path, or at its `.tmp` or `.mutex` path: the lock scripts follow it and may overwrite its target.
- Don't run a command, or any part of it, as another user (`sudo`, `su`, `runuser`, setuid programs). `syncdirector` may not be able to signal those processes, so a shutdown may not stop them, and the job leaves its locks for a person. Run `syncdirector` as the user the commands need.
- Don't run `syncdirector` as PID 1, such as the entry point of a container with no init, or as a child subreaper. Processes an action leaves behind are then reparented to `syncdirector`, which never reaps them, so their zombies keep the action's process group alive and every kill ends with an unknown outcome that leaves the job's locks for a person. In a container, run it under an init (`docker run --init`, or `tini` as the entry point).

### Preparing SSH access to a lock host

Do this on each instance host, for each lock host in its config, before the first run that uses it.

`syncdirector` connects only with what the `hosts` entry names: `~/.ssh/config`, the SSH agent, and the default `~/.ssh/id_*` keys are not used. It never adds a host key and never prompts, so the user `syncdirector` runs as must already be able to log in to the lock host as the entry's `user`, with the entry's `private_ssh_key`, with no password, passphrase, or prompt, and the lock host's key must already be in that user's `~/.ssh/known_hosts`. Setting up the key and the lock host's `authorized_keys` is outside `syncdirector`. The key file is read only at start-up, so a replaced key is used from the next start.

Use the `address` and `port` exactly as the `hosts` entry has them: known_hosts entries are matched by that name, so a key accepted under another name or IP for the same host does not count. Paramiko matches a known_hosts name exactly or by its hash; wildcard (`*.example.com`) and negated patterns do not match.

1. As the service user, connect once and accept the lock host's key. Before answering yes, compare the fingerprint shown with the lock host's own (`ssh-keygen -lf` on its host public key):

    ```sh
    export SERVICE_USER=<service-user> && export LOCK_USER=<hosts-entry-user> && export LOCK_ADDRESS=<hosts-entry-address> && export LOCK_PORT=<hosts-entry-port> && export LOCK_KEY=<hosts-entry-private_ssh_key>
    sudo -H -u "$SERVICE_USER" ssh -F /dev/null -o IdentitiesOnly=yes -o IdentityAgent=none -o GlobalKnownHostsFile=/dev/null -i "$LOCK_KEY" -p "$LOCK_PORT" "$LOCK_USER@$LOCK_ADDRESS" true
    ```

1. Check that the login works as `syncdirector` makes it: no `~/.ssh/config`, no agent, no other keys, no prompt. It prints `ok`, or fails with the reason:

    ```sh
    sudo -H -u "$SERVICE_USER" ssh -F /dev/null -o IdentitiesOnly=yes -o IdentityAgent=none -o GlobalKnownHostsFile=/dev/null -o BatchMode=yes -o StrictHostKeyChecking=yes -i "$LOCK_KEY" -p "$LOCK_PORT" "$LOCK_USER@$LOCK_ADDRESS" echo ok
    ```

## Local commands

Each action's `local_command` is run by `bash -c` on the instance host, in its own process group, with stdin closed. Shell features (quoting, pipes, globs, `&&`, variables, and bash syntax such as `[[ ]]`, `pipefail`, and `&>`) work as written. Each line the command writes to stdout or stderr is logged as it arrives; a line also ends at `\r`, so that progress output such as `rsync --info=progress2` is logged as it goes.

An action succeeds if and only if its exit code is 0 and its process group is empty once it exits. The log's `action start` line records the action's pgid.

Actions have no timeout. The `syncdirector_action_running_since_seconds` gauge holds the start time of the running action, so that an alert rule can catch one that has run too long (see [Metrics](#metrics)).

### Writing local commands

`syncdirector` runs each command in its own process group, and on shutdown, or when the command exits and leaves processes in that group, kills that process group. It does nothing more, and this follows from that:

- **Locks do not fence.** A lock tells other `syncdirector` instances to wait; it does not stop anything else from touching the shared data, and a person can clear a lock while its holder runs. Prefer idempotent, restartable commands (e.g. `rsync`).
- **Only the process group is killed.** Processes that leave it (`setsid`, daemons, `nohup`, `foo &` that detaches) keep running after a shutdown. Do not start processes that outlive the command. One that keeps the command's stdout or stderr open also keeps two of syncdirector's threads and pipes open for the life of the instance.
- **A command must wait for its children.** A background process still running when the command exits is killed, and the action fails.
- **Work on other hosts is the command's own.** Killing a local `ssh` closes its session, but the remote command is not signalled unless it has a terminal. Use `ssh -tt` so that the remote command gets `SIGHUP` when the session closes, or make the remote work safe to overlap.
- **SSH in commands is not syncdirector's.** A command's `ssh` and `rsync` use the service user's `~/.ssh/config` and keys, not `hosts`.

## Running

On start-up `syncdirector` takes its pid file, `pid_file_dir/syncdirector-<instance_id>.pid`; starts the metrics server; and starts the scheduler. It exits non-zero if another instance with the same `instance_id` is running on the host, or if its metrics port is already in use. A pid file left by an instance that crashed does not stop the next start. Logs are JSON lines on stdout; under `systemd`, read them with `journalctl -u <unit>`.

### Run-once

With `SYNCDIRECTOR_RUNONCE=1` the instance runs one tick and exits: 0 if every job ended with outcome `succeeded` (see [Metrics](#metrics)), and 1 otherwise, including a job skipped on a lock timeout or one that left a lock.

### Dry-run

A dry-run is run-once mode with each action's command replaced by `echo "syncdirector dry-run <job>/<action>"`. Everything else is as in a real run-once: the pid file, the metrics server, every connection, every lock, and the exit code. The commands themselves, and any hosts they reach, are not checked. Commands are not logged, since they can carry secrets.

- **The instance must not be running.** A dry-run takes the same pid file, so it cannot run while an instance with this `instance_id` is running on this host.
- **It holds real locks.** Other instances wait for them as for any other run. Its lock files carry `mode=dry-run`, so a waiter's logs show that the holder is a dry-run.

### Forcing a run now

On `SIGHUP` an instance in cron mode runs a tick at once. A tick already in progress makes it skip, with `syncdirector_ticks_skipped_total` incremented with reason `in_progress`. In run-once mode, and during a shutdown, `SIGHUP` is logged and ignored.

```sh
export PID_FILE_DIR=<pid_file_dir> && export INSTANCE_ID=<instance_id>
kill -HUP "$(cat "$PID_FILE_DIR/syncdirector-$INSTANCE_ID.pid")"
```

### Shutdown

`SIGTERM` or `SIGINT` starts a shutdown, which is best-effort under one cap:

1. A lock wait is interrupted, and a running action is killed: its process group gets `TERM`, then `KILL` after `kill_grace` seconds. A job stopped this way ends with outcome `shutdown`; it is not an action failure.
1. The job releases its locks.
1. The metrics server keeps serving for `metrics.linger` seconds, so that a scrape can collect the final counts, and the instance exits: 0 in cron mode, and in run-once mode as in [Run-once](#run-once).
1. If the tick has not ended 60 seconds after the signal (the shutdown timeout), each lock not yet released is logged and counted in `syncdirector_locks_left_total` with reason `shutdown_timeout`, the metrics server lingers, and the instance exits 1. Those locks are abandoned.

A second `SIGTERM` or `SIGINT` means "exit now": the running action's process group is killed with `KILL`, and the instance exits 1 at once, without the linger. Its locks are abandoned.

`kill_grace` may be at most half of the shutdown timeout, so that a job has some time left to release its locks after the kill. A slow lock host can take longer: one remote attempt can take four `connect_timeout`s and a `lock_operation_timeout`. A `release_wait_time` close to the shutdown timeout leaves one release attempt per lock during a shutdown.

### systemd

`syncdirector` runs as a `systemd` template unit, one instance per config. The unit sets:

- `KillMode=mixed`: `systemd` sends `SIGTERM` only to `syncdirector`'s main process, so `syncdirector` controls the order of shutdown. With the default `control-group`, every process in the cgroup would get `SIGTERM` at once, including the commands `syncdirector` is about to kill in order. At `TimeoutStopSec` `systemd` sends `SIGKILL` to everything left in the cgroup, which also catches processes that left a command's process group.
- `TimeoutStopSec` above the shutdown timeout plus `metrics.linger`, so that `systemd` does not kill `syncdirector` while it lingers: `120s` with the defaults.

## Metrics

`syncdirector` serves Prometheus metrics at `http://<metrics.addr>:<metrics.port>/metrics`, by default on `0.0.0.0:9090`. Each instance on a host needs its own port.

A metric records that something happened; which ones raise alarms is decided by alert rules outside `syncdirector`. Every metric has the prefix `syncdirector_` and the label `instance_id`:

| Metric | Type | Labels | Changes when |
|---|---|---|---|
| `jobs_total` | counter | `job_id`, `outcome` | Once per job, at `job end`. `outcome` is `succeeded`, `action_failed`, `lock_timeout`, `acquire_error`, `exception`, `shutdown`, or `lock_left`, which overrides the others |
| `job_duration_seconds` | histogram | `job_id` | At `job end`, whatever the outcome |
| `action_failures_total` | counter | `job_id`, `action_id`, `reason` | An action fails. `reason` is `exit_code`, `left_processes`, or `start_error` |
| `action_running_since_seconds` | gauge | `job_id`, `action_id` | The running action's start time (Unix seconds). The series is removed when `syncdirector` is done with the action, including when its outcome is unknown and it may still be running; `locks_left_total` records that case |
| `lock_wait_seconds` | histogram | `job_id`, `lock_host`, `lock_path` | Once per lock, from its first acquire attempt to acquiring it or giving up |
| `lock_attempts_total` | counter | `job_id`, `lock_host`, `lock_path`, `op`, `result` | Every acquire or release attempt. `op` is `acquire` or `release`; `result` is the status (`ACQUIRED`, `HELD`, `BUSY`, `RELEASED`, `NOTOURS`, `ABSENT`, or `ERROR_<reason>`), `HOSTKEY`, `AUTH`, or `TRANSIENT_CONNECT`, `TRANSIENT_TIMEOUT`, `TRANSIENT_OUTPUT`, or `TRANSIENT_OTHER` |
| `lock_waits_timed_out_total` | counter | `job_id`, `lock_host`, `lock_path` | `acquire_timeout` is reached |
| `releases_given_up_total` | counter | `job_id`, `lock_host`, `lock_path`, `reason` | A release gives up. `reason` is `TIMEOUT`, `PERM`, `NOTFILE`, `MUTEXNOTFILE`, or `HOSTKEY` |
| `locks_left_total` | counter | `job_id`, `lock_host`, `lock_path`, `reason` | A lock is left for a person. `reason` is `unknown_outcome` or `shutdown_timeout` |
| `ticks_skipped_total` | counter | `reason` | A tick is skipped. `reason` is `in_progress` |

The outcomes that need a person mostly happen during a shutdown, and the linger gives a scrape the chance to collect them; a scrape can still miss them, so these metrics are best effort and the log lines are the durable record. Start-up failures have no metric, since the instance exits before the metrics server is serving. Two rules catch an instance stopping however it stopped, including `SIGKILL` and the OOM killer:

- `changes(process_start_time_seconds[1h]) > 0`, for a restart.
- `up == 0`, for an instance that has not come back.

## Clearing an abandoned lock

A waiter's error log names the lock host, the path, and the holder's lock file contents.

If any step cannot be completed (e.g. a host cannot be reached), do not clear the lock.

1. Read the lock and note its `token`, `hostname`, `instance_id`, and `job_id`:

    ```sh
    export LOCK_HOST=<user>@<lock-host> && export LOCK_PORT=<port> && export LOCK_KEY=<private-key-path> && export LOCK_PATH=<lock-path>
    ssh -p "$LOCK_PORT" -i "$LOCK_KEY" "$LOCK_HOST" "cat '$LOCK_PATH'"
    ```

    Use the `address`, `user`, `port`, and `private_ssh_key` of the lock host's `hosts` entry, so that the commands reach the same host as `syncdirector`; `user` must be that entry's user or root.

1. Check that the run holding the lock has ended. On `hostname`, find the token in the holder instance's log, and look at the holder instance's process:

    ```sh
    export HOLDER_HOST=<user>@<hostname> && export UNIT=<holder-systemd-unit> && export TOKEN=<token> && export HOLDER_PID=<pid>
    ssh "$HOLDER_HOST" "journalctl -u '$UNIT' | grep -F '$TOKEN'"
    ssh "$HOLDER_HOST" "systemctl show -p ActiveEnterTimestamp '$UNIT'; ps -o pid=,lstart=,args= -p '$HOLDER_PID'"
    ```

    The run has ended if any of these holds:

    - The log has a `job end` or `release gave up` line for the token.
    - The holder instance is stopped.
    - The unit's `ActiveEnterTimestamp` is later than the lock file's `acquired_at`: a run cannot outlive its process.
    - No process with the lock file's `pid` is running, or the one running started after `acquired_at`.

    The last two do not need the log, which may have been rotated out.

1. Check that none of the job's commands are still running. The log's `action start` lines for the token give each action's pgid:

    ```sh
    export PGID=<pgid>
    ssh "$HOLDER_HOST" "pgrep -a -g '$PGID'"
    ```

    No output means nothing is left in that process group. Then check any host its commands reach (e.g. through `ssh`).

1. Remove the lock file under the mutex, only if it still holds the token from step 1. Someone else may have cleared the lock, and another instance taken it, while you worked through steps 2 and 3. Never remove the mutex file (see [Don't do this](#dont-do-this)). The command takes the mutex the same way the lock scripts do (`flock -n` on a descriptor), so it runs on any lock host `syncdirector` runs on. It never creates the mutex, and does nothing if the mutex is missing or held at that moment; then run it again:

    ```sh
    ssh -p "$LOCK_PORT" -i "$LOCK_KEY" "$LOCK_HOST" "sh -c '[ -f \"\$1.mutex\" ] && command exec 9>>\"\$1.mutex\" && flock -n 9 || { echo \"mutex busy or missing: run step 4 again\"; exit 1; }; if grep -qxF \"token=\$2\" \"\$1\"; then rm \"\$1\" && echo removed; else echo \"token changed: start again from step 1\"; fi' sh '$LOCK_PATH' '$TOKEN'"
    ```

## Migrating from rsyncdirector

`syncdirector` replaces `rsyncdirector`. The differences an existing config and deployment need:

- **Env vars** use the prefix `SYNCDIRECTOR_`: `SYNCDIRECTOR_CONFIG`, `SYNCDIRECTOR_DRYRUN`, `SYNCDIRECTOR_RUNONCE`, and `SYNCDIRECTOR_LOG_LEVEL` (see [Configuration](#configuration)).
- **`rsync_id`** becomes `instance_id`.
- **`blocks_on` and `lock_files`** become `locks`: a job waits for a lock and takes it in one step. Connection details for remote locks move to `hosts`, named from each lock's `host`.
- **`sync` and `command` actions** become `local_command`s. A `type: remote` job's `user`, `host`, `port`, and `private_ssh_key` go into the command itself, e.g. `rsync -e 'ssh -p <port> -i <key>' <source> <user>@<host>:<dest>`.
- **Metric names** use the prefix `syncdirector_` (see [Metrics](#metrics)).
- **The pid file** is `syncdirector-<instance_id>.pid`.

## Installing

```sh
pip install syncdirector
```

Then write a config (see [Configuration](#configuration)), prepare SSH access to each lock host (see [Preparing SSH access to a lock host](#preparing-ssh-access-to-a-lock-host)), and run it under a `systemd` unit set up as in [systemd](#systemd).

## Building, Developing, and Testing

This requires a compatible version of Python in your path from which the path to the interpreter can be gleaned by running `which python<version>`. See the `requires-python` entry in `pyproject.toml` at the root of the repo for the currently required version of Python.

Once that is installed, run `./run-tests.sh --dev-setup` to create a development virtual environment in `~/.virtualenvs/syncdirector`.

### Building a Distribution

Remove `build` and `dist` first: setuptools does not remove a file deleted from the source from `build`, so a distribution built over an old one still ships it.

```bash
rm -rf build dist
python -m build
twine check dist/*
```

#### Uploading to PyPi

1. Generate an API token and add the requisite `[pypi]` entry to the `~/.pypirc` file
    ```ini
    [pypi]
    username = __token__
    password = <API-token>
    ```

1. Then upload the artifacts to PyPi
    ```bash
    python -m twine upload --repository pypi dist/*
    ```

#### Uploading to Nexus

In my case, I have an instance of Nexus running in my network with a `~/.pypirc` file configured for it and publish the artifacts there with the following command:

```bash
export NEXUS_CERT=<path-to-nexus-cert> && export REPOSITORY=<pypi-dev|pypi-release>
twine upload --cert "$NEXUS_CERT" --verbose --repository "$REPOSITORY" dist/*
```

### Installing a Test Build

To try a build on other hosts before it is published:

1. Build the wheel as in [Building a Distribution](#building-a-distribution), and copy it to the test host.
    ```bash
    export TEST_HOST=<test-host>
    scp dist/syncdirector-*.whl "$TEST_HOST:/tmp/"
    ```

1. On the test host, install it into a virtual environment, with the Python version that `pyproject.toml`'s `requires-python` names.
    ```bash
    export PYTHON=<path-to-python> && export VENV_DIR=<venv-dir>
    "$PYTHON" -m venv "$VENV_DIR"
    "$VENV_DIR/bin/pip" install /tmp/syncdirector-*.whl
    ```

1. Write a config and prepare SSH access to each lock host, as in [Installing](#installing). The user that runs `syncdirector` must be able to write `pid_file_dir`.

1. Run a dry-run first, then a run-once, as that user (see [Dry-run](#dry-run) and [Run-once](#run-once)).
    ```bash
    export VENV_DIR=<venv-dir> && export SYNCDIRECTOR_CONFIG=<config-path>
    SYNCDIRECTOR_DRYRUN=1 "$VENV_DIR/bin/syncdirector"
    SYNCDIRECTOR_RUNONCE=1 "$VENV_DIR/bin/syncdirector"
    ```

1. To run it on its cron schedule, run `"$VENV_DIR/bin/syncdirector"` with neither variable set, or under a `systemd` unit set up as in [systemd](#systemd).

To install a newer build, repeat the first two steps. `pip install` skips a wheel whose version is already installed, so add `--force-reinstall` to replace a build with the same version.

### Running the Tests

The tests need `docker`, `flock`, `rsync`, and `ssh-keygen` on the test host, and the user running them must be able to run `docker`. `run-tests.sh` checks for them, generates the test SSH keys, and builds the test image; the tests start and stop their own containers.

From the root of the repo run:

```bash
./run-tests.sh
```

`-i` runs only the unit tests, `--setup-only` sets up the test environment without running the tests, and `-h` lists the other options.

### Setting Up to Run and Debug Integration Tests in VSCode

1. Enable the following in your VSCode settings (Workspace or User settings)
    ```json
    "python.analysis.typeCheckingMode": "basic"
    ```

1. Export the path to the required version of Python that you want to use. If you already have one that will suffice, skip this step.
    ```bash
    export SYNCDIRECTORINTTEST_PYTHON=<path-to-python-binary>
    ```

1. Set up the test environment. The following creates a `.env` file at the root of the repository, which VSCode reads while running the tests, and builds the test image.
    ```bash
    ./run-tests.sh --dev-setup
    ```

1. Add a `.vscode/settings.json` that runs the tests with `pytest`, loads the `.env` file, and passes `-s`. Without `-s`, `pytest` captures stdin, and the tests' Fabric calls to the containers fail.
    ```json
    {
      "python.testing.cwd": "${workspaceFolder}",
      "python.envFile": "${workspaceFolder}/.env",
      "python.testing.unittestEnabled": false,
      "python.testing.pytestEnabled": true,
      "python.testing.pytestArgs": [
        "-s",
        "-v",
        "syncdirector"
      ],
      "debug.internalConsoleOptions": "openOnSessionStart"
    }
    ```

1. Select the `~/.virtualenvs/syncdirector` interpreter (`CTRL+SHIFT+P`, **Python: Select Interpreter**), then click on the **Testing** icon in the left-hand side-bar. You should see a list of all of the tests that you can now run or debug. Even though the tests use the `unittest` library, `pytest` is the test configuration in VSCode that works for running and debugging them.

    > If you do not see any tests listed or see an error in the panel check the **Output** Panel and select **Python** from the dropdown menu for any relevant error messages.

1. `--dev-setup` sets `SYNCDIRECTORINTTEST_WAITFOR_TIMEOUT_SECONDS` to 1000 in the `.env` file, rather than the default of 10, so that no wait in the tests expires while you are stepping through the code, whether you are paused in the test or in the `syncdirector` instance under test, a child process that the debugger also attaches to. A test that checks how long something takes, such as a shutdown that must interrupt a lock wait, still fails if you pause inside it. Export a different value before running it to override it. Only `--dev-setup` writes the `.env` file, and re-running it overwrites any changes made to it.

### Setting up to Develop in VSCode

1. Install the **Black Formatter** extension from Microsoft.
1. Open a Python file in VS Code.
1. Right-click on the editor to display the context menu.
1. Select **Format Document With....**
1. Select **Configure Default Formatter...** from the drop-down menu.
1. Select **black** as your preferred formatter extension from the list.

### Dependency Management

First-order dependencies for `requirements.txt` and `requirements_test.txt` are defined in the respective `.in` files. If you make updates to the first-order dependencies you need to "compile" the full dependency list. First, ensure that `pip-tools` is installed in your dev virtual environment. `dev` dependencies are just defined in `requirements_dev.txt`.

```bash
pip install .[dev]
pip install .[test]
```

Then run the following

```bash
pip-compile -v --no-emit-trusted-host --no-emit-index-url requirements.in
pip-compile -v --no-emit-trusted-host --no-emit-index-url requirements_test.in
```

#### Vulnerability Scanning

If you have a [Safety](https://safetycli.com) account you can run `safety scan` to check for any dependency vulnerabilities.

## Diagrams

The sources are the `.dot` files in [syncdirector/resources/diagrams](syncdirector/resources/diagrams). After changing one, regenerate the SVGs with that directory's `render.sh`, which needs Graphviz's `dot`.

The colors mean:

- **Blue**: start, end, or success.
- **Green**: touches files, processes, or hosts.
- **Yellow**: a decision.
- **Orange**: a signal, or a result that is retried.
- **Red**: a skip, a failure, or something left for a person.

### Process lifecycle

Start-up, scheduling, signals, and shutdown (see [Running](#running)).

![Process lifecycle](syncdirector/resources/diagrams/lifecycle.svg)

### One tick

Every job, in config order, acquires its locks, runs its actions, and releases the locks it acquired (see [Locks](#locks) and [Local commands](#local-commands)).

![One tick](syncdirector/resources/diagrams/run.svg)

### Lock scripts

What `acquire` and `release` do on the lock host, under the lock's mutex (see [Acquire](#acquire) and [Release](#release)).

![Lock scripts](syncdirector/resources/diagrams/lock.svg)

### Coordination across hosts

The example from the [Overview](#overview): two instances on different hosts that list the same lock on `backup01`.

![Coordination across hosts](syncdirector/resources/diagrams/coordination.svg)
