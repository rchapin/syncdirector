from prometheus_client import Counter, Gauge, Histogram

PREFIX = "syncdirector"

DURATION_BUCKETS = (
    0.01,
    0.1,
    0.5,
    1,
    10,
    30,
    60,
    300,
    600,
    1800,
    3600,
    7200,
    14400,
    28800,
)

WAIT_BUCKETS = DURATION_BUCKETS + (86400, 172800, 604800, 1209600)

LOCK_LABELS = ["instance_id", "job_id", "lock_host", "lock_path"]

JOBS_STARTED = Counter(
    f"{PREFIX}_jobs_started_total",
    "Jobs started",
    labelnames=["instance_id", "job_id"],
)

JOBS = Counter(
    f"{PREFIX}_jobs_total",
    "Jobs ended, by outcome",
    labelnames=["instance_id", "job_id", "outcome"],
)

JOB_DURATION = Histogram(
    f"{PREFIX}_job_duration_seconds",
    "Duration of a job, whatever its outcome",
    labelnames=["instance_id", "job_id"],
    buckets=DURATION_BUCKETS,
)

ACTION_FAILURES = Counter(
    f"{PREFIX}_action_failures_total",
    "Actions failed, by reason",
    labelnames=["instance_id", "job_id", "action_id", "reason"],
)

ACTION_RUNNING_SINCE = Gauge(
    f"{PREFIX}_action_running_since_seconds",
    "Start time, in Unix seconds, of the running action",
    labelnames=["instance_id", "job_id", "action_id"],
)

LOCK_WAIT = Histogram(
    f"{PREFIX}_lock_wait_seconds",
    "Time from a lock's first acquire attempt to acquiring it or giving up",
    labelnames=LOCK_LABELS,
    buckets=WAIT_BUCKETS,
)

LOCK_ATTEMPTS = Counter(
    f"{PREFIX}_lock_attempts_total",
    "Acquire and release attempts, by result",
    labelnames=LOCK_LABELS + ["operation", "result"],
)

LOCK_WAITS_TIMED_OUT = Counter(
    f"{PREFIX}_lock_waits_timed_out_total",
    "Lock waits that reached acquire_timeout",
    labelnames=LOCK_LABELS,
)

RELEASES_GIVEN_UP = Counter(
    f"{PREFIX}_releases_given_up_total",
    "Releases given up, by reason",
    labelnames=LOCK_LABELS + ["reason"],
)

LOCKS_LEFT = Counter(
    f"{PREFIX}_locks_left_total",
    "Locks left for a person, by reason",
    labelnames=LOCK_LABELS + ["reason"],
)

TICKS_SKIPPED = Counter(
    f"{PREFIX}_ticks_skipped_total",
    "Ticks skipped, by reason",
    labelnames=["instance_id", "reason"],
)
