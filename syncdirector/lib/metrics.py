from prometheus_client import Counter, Gauge, Histogram, start_http_server

from syncdirector.lib.logging import Logger

PREFIX = "syncdirector"

RUNS_COMPLETED = Counter(
    f"{PREFIX}_runs_completed", "Number of runs completed", labelnames=["rsync_id"]
)

ACTION_EXECUTION_ERR = Counter(
    f"{PREFIX}_action_exec_err",
    "Number of action execution errors",
    labelnames=["rsync_id", "job_id", "action_id"],
)

JOB_DURATION = Histogram(
    name=f"{PREFIX}_job_duration_seconds",
    documentation="Duration of job in seconds",
    labelnames=["rsync_id", "job_id"],
    buckets=(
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
    ),
)

JOB_SKIPPED_FOR_BLOCK_TIMEOUT_COUNTER = Counter(
    f"{PREFIX}_job_skipped_for_block_timeout",
    "Number of times a job is skipped because a block timedout",
    labelnames=["rsync_id", "job_id"],
)

JOB_ABORTED_FOR_FAILED_ACTION_ERR = Counter(
    f"{PREFIX}_job_aborted_for_failed_action_err",
    "Number of times a job is aborted because of a failed command",
    labelnames=["rsync_id", "job_id", "action_id"],
)

JOB_ABORTED_FOR_EXCEPTION_ERR = Counter(
    f"{PREFIX}_job_aborted_for_exception_err",
    "Number of times a job is aborted because of an exception thrown by running the command",
    labelnames=["rsync_id", "job_id", "action_id"],
)

BLOCKED_COUNTER = Counter(
    f"{PREFIX}_blocked", "Number of times a job is blocked", labelnames=["rsync_id", "job_id"]
)

BLOCKED_DURATION = Histogram(
    f"{PREFIX}_blocked_seconds",
    "Time blocked in seconds",
    labelnames=["rsync_id", "job_id"],
    buckets=(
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
        86400,
        172800,
        604800,
        1209600,
    ),
)

BLOCK_FILE_ERR = Counter(
    f"{PREFIX}_block_file_err",
    "Number of block file errors",
    labelnames=["rsync_id", "job_id"],
)

LOCK_FILES = Gauge(
    f"{PREFIX}_lock_files",
    "Number of currently existing lock files",
    labelnames=["rsync_id", "job_id"],
)

PID_FILE_ERR = Counter(
    f"{PREFIX}_pid_file_err",
    "Number of pid file errors",
    labelnames=["rsync_id"],
)

PATH = "/metrics"


class Metrics(object):
    def __init__(self, logger: Logger, addr: str, port: str) -> None:
        self.logger = logger.bind(address=addr, port=port)
        self.addr = addr
        self.port = port
        self.thread = None
        self.running = False

    def start(self):
        if not self.running:
            self.running = True
            # start_http_server binds and listens before it returns, so the server is up here.
            self.prometheus_httpd, self.prometheus_thread = start_http_server(
                port=int(self.port), addr=self.addr
            )
            self.logger.info("metrics server started", path=PATH)
        else:
            self.logger.info("Metrics http server already running")

    def stop(self):
        if self.running:
            self.prometheus_httpd.shutdown()
            self.prometheus_httpd.server_close()
            self.prometheus_thread.join()
            self.running = False
            self.logger.info("Metrics http server stopped")
        else:
            self.logger.info("Metrics http is not running")
