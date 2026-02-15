from datetime import datetime
from enum import Enum
import urllib.parse
import os
from typing import Union

LOG_STRING = "{timestamp} {event} {job_name} {args}"

class Job(Enum):
    SCHEDULER = "scheduler"
    MEMCACHED = "memcached"
    BARNES = "barnes"
    BLACKSCHOLES = "blackscholes"
    CANNEAL = "canneal"
    FREQMINE = "freqmine"
    RADIX = "radix"
    STREAMCLUSTER = "streamcluster"
    VIPS = "vips"


JobName = Union[Job, str]

class SchedulerLogger:
    def __init__(self, logfile: str | None = None):
        # Prefer explicit logfile arg, then JOBS_LOG env var, else timestamped file
        out_path = logfile or os.getenv("JOBS_LOG")

        if out_path:
            # If user provides a directory-less filename, dirname == "" -> avoid makedirs error
            out_dir = os.path.dirname(out_path)
            if out_dir:
                os.makedirs(out_dir, exist_ok=True)

            self.file_name = out_path
            # line-buffered so logs appear immediately
            self.file = open(out_path, "w", buffering=1)
        else:
            start_date = datetime.now().strftime("%Y%m%d_%H%M%S")
            self.file_name = f"log{start_date}.txt"
            self.file = open(self.file_name, "w", buffering=1)

        self._log("start", Job.SCHEDULER)

    def _log(self, event: str, job_name: JobName, args: str = "") -> None:
        name = job_name if isinstance(job_name, str) else job_name.value
        self.file.write(
            LOG_STRING.format(
                timestamp=datetime.now().isoformat(),
                event=event,
                job_name=name,
                args=args,
            ).strip() + "\n"
        )
        # buffering=1 already flushes on newline; flush() here is optional.
        # self.file.flush()

    def job_start(self, job: Job, initial_cores: list[str], initial_threads: int) -> None:
        assert job != Job.SCHEDULER, "You don't have to log SCHEDULER here"
        self._log("start", job, "[" + ",".join(str(i) for i in initial_cores) + "] " + str(initial_threads))

    def job_end(self, job: Job) -> None:
        assert job != Job.SCHEDULER, "You don't have to log SCHEDULER here"
        self._log("end", job)

    def update_cores(self, job: Job, cores: list[str]) -> None:
        assert job != Job.SCHEDULER, "You don't have to log SCHEDULER here"
        self._log("update_cores", job, "[" + ",".join(str(i) for i in cores) + "]")

    def job_pause(self, job: Job) -> None:
        assert job != Job.SCHEDULER, "You don't have to log SCHEDULER here"
        self._log("pause", job)

    def job_unpause(self, job: Job) -> None:
        assert job != Job.SCHEDULER, "You don't have to log SCHEDULER here"
        self._log("unpause", job)

    def custom_event(self, job: Job, comment: str):
        self._log("custom", job, urllib.parse.quote_plus(comment))

    def end(self) -> None:
        self._log("end", Job.SCHEDULER)
        self.file.close()

    def get_file_name(self) -> str:
        return self.file_name
