import os
import subprocess
from time import sleep, monotonic
from threading import Thread
from typing import Optional, List

import psutil
import docker

from scheduler_logger import SchedulerLogger, Job


class SchedulerController:
    """
    Implements 'Policy 2026 by Tobias' (Part 4, Q2).

    Summary (from the spec):
      - Memcached uses 3 threads (configured externally) and is pinned dynamically to:
          * 1 core:  [0]
          * 2 cores: [0,1]
          * 3 cores: [0,1,2]
        based on CPU utilization of cores 0..2 sampled every 0.2s and smoothed by averaging
        with the previous measurement.

      - Batch jobs split into two groups:
          Group A (dedicated cores 2&3, 2 threads, sequential):
              freqmine, streamcluster, canneal
              When memcached uses 3 cores, restrict the running job to core 3 only.

          Group B (opportunistic, sequential):
              radix, vips, barnes, blackscholes
              Run on core 1 only *while* memcached uses 1 core; pause otherwise.
              Start with 1 thread, except barnes and blackscholes which can use 2 threads
              on cores 1&2 (only while memcached is on core 0; they get paused whenever memcached expands).

      - Once either group finishes, finish the remaining jobs from the other group on cores 2&3,
        leaving cores 0&1 for memcached (memcached may still scale to 3 cores; then the running
        batch job is restricted to core 3).
    """

    # --- Policy thresholds (as specified) ---
    SAMPLE_INTERVAL_S = 0.2

    # Scaling decisions are based on "total util" of cores assigned to memcached:
    # 1-core: util(core0) in [0,100]
    # 2-core: util(core0)+util(core1) in [0,200]
    # 3-core: util(core0)+util(core1)+util(core2) in [0,300]
    TH_1_TO_2 = 80.0
    TH_1_TO_3 = 95.0
    TH_2_TO_1 = 70.0
    TH_2_TO_3 = 170.0
    TH_3_TO_2 = 160.0

    def __init__(self):
        self.client = docker.from_env()

        # logger path: env var JOBS_LOG (singular) or constructor arg
        logpath = os.getenv("JOBS_LOG", None)
        self.LOG = SchedulerLogger(logfile=logpath)

        # memcached process
        self.mem_pid = self._get_memcached_pid()
        self.mem_proc = psutil.Process(self.mem_pid)

        # current pinning state
        self.memcached_cores: List[int] = [0]  # start conservative; will expand quickly if needed
        self._apply_memcached_cores(self.memcached_cores)

        # smoothing state
        self._prev_core_utils: Optional[List[float]] = None  # utils for cores [0,1,2]

        # Job queues (as specified)
        self.group_a = [Job.FREQMINE, Job.STREAMCLUSTER, Job.CANNEAL]
        self.group_b = [Job.RADIX, Job.VIPS, Job.BARNES, Job.BLACKSCHOLES]

        # currently running containers (docker SDK objects)
        self.a_container = None
        self.a_job: Optional[Job] = None

        self.b_container = None
        self.b_job: Optional[Job] = None

        # once either group completes, we switch to "finish remaining on 2,3" mode
        self.finish_mode = False

        # log memcached start (threads are configured outside; we log cores only)
        self.LOG.job_start(Job.MEMCACHED, [str(c) for c in self.memcached_cores], 3)

    # -------------------- memcached utils --------------------

    def _get_memcached_pid(self) -> int:
        out = subprocess.check_output(["pgrep", "-x", "memcached"])
        return int(out.strip())

    def _apply_memcached_cores(self, cores: List[int]) -> None:
        mask = ",".join(str(c) for c in cores)
        # needs passwordless sudo or controller run under sudo
        os.system(f"sudo taskset -pc {mask} {self.mem_pid}")
        self.memcached_cores = cores
        self.LOG.update_cores(Job.MEMCACHED, [str(c) for c in cores])

    def _sample_core_utils_012(self) -> List[float]:
        # non-blocking sample of per-cpu utilization since last call
        utils = psutil.cpu_percent(interval=None, percpu=True)
        # ensure indices exist
        return [float(utils[i]) for i in (0, 1, 2)]

    def _smoothed_core_utils_012(self) -> List[float]:
        cur = self._sample_core_utils_012()
        if self._prev_core_utils is None:
            self._prev_core_utils = cur
            return cur
        sm = [(c + p) / 2.0 for c, p in zip(cur, self._prev_core_utils)]
        self._prev_core_utils = sm
        return sm

    def _decide_memcached_cores(self, smoothed_utils_012: List[float]) -> List[int]:
        # total utilization across currently-assigned memcached cores
        if self.memcached_cores == [0]:
            total = smoothed_utils_012[0]
            if total > self.TH_1_TO_3:
                return [0, 1, 2]
            if total > self.TH_1_TO_2:
                return [0, 1]
            return [0]

        if self.memcached_cores == [0, 1]:
            total = smoothed_utils_012[0] + smoothed_utils_012[1]
            if total < self.TH_2_TO_1:
                return [0]
            if total > self.TH_2_TO_3:
                return [0, 1, 2]
            return [0, 1]

        # [0,1,2]
        total = smoothed_utils_012[0] + smoothed_utils_012[1] + smoothed_utils_012[2]
        if total < self.TH_3_TO_2:
            return [0, 1]
        return [0, 1, 2]

    # -------------------- docker helpers --------------------

    def _cleanup_old(self) -> None:
        for c in self.client.containers.list(all=True, filters={"label": ["scheduler=true"]}):
            try:
                c.kill()
            except Exception:
                pass
            try:
                c.remove(force=True)
            except Exception:
                pass

    def _image_for_job(self, job: Job) -> str:
        suite = "splash2x" if job == Job.RADIX else "parsec"
        return f"anakli/cca:{suite}_{job.value}"

    def _cmd_for_job(self, job: Job, threads: int) -> str:
        suite = "splash2x" if job == Job.RADIX else "parsec"
        return f"./run -a run -S {suite} -p {job.value} -i native -n {threads}"

    def _start_job(self, job: Job, cpuset: str, threads: int):
        img = self._image_for_job(job)
        cmd = self._cmd_for_job(job, threads)
        c = self.client.containers.run(
            img,
            cmd,
            detach=True,
            name=job.value,
            cpuset_cpus=cpuset,
            labels={"scheduler": "true"},
            remove=False,
        )
        self.LOG.job_start(job, cpuset.split(","), threads)
        return c

    def _container_done(self, c) -> bool:
        try:
            c.reload()
            return c.status in ("exited", "dead")
        except Exception:
            return True

    def _pause(self, job: Job, c) -> None:
        try:
            c.pause()
            self.LOG.job_pause(job)
        except Exception:
            pass

    def _unpause(self, job: Job, c) -> None:
        try:
            c.unpause()
            self.LOG.job_unpause(job)
        except Exception:
            pass

    def _update_cpuset(self, job: Job, c, cpuset: str) -> None:
        try:
            c.update(cpuset_cpus=cpuset)
            self.LOG.update_cores(job, cpuset.split(","))
        except Exception:
            pass

    # -------------------- policy logic --------------------

    def _desired_cpuset_group_a(self) -> str:
        # If memcached uses 3 cores (0-2), leave core 2 to memcached and restrict batch to core 3.
        if self.memcached_cores == [0, 1, 2]:
            return "3"
        return "2,3"

    def _step_group_a(self) -> None:
        # start next if none running
        if self.a_container is None and self.group_a:
            self.a_job = self.group_a.pop(0)
            cpuset = self._desired_cpuset_group_a()
            self.a_container = self._start_job(self.a_job, cpuset=cpuset, threads=2)

        # if running: keep cpuset updated
        if self.a_container is not None and self.a_job is not None:
            desired = self._desired_cpuset_group_a()
            # only update if needed
            try:
                current = self.a_container.attrs["HostConfig"]["CpusetCpus"]
            except Exception:
                current = None
            if current != desired:
                self._update_cpuset(self.a_job, self.a_container, desired)

            # check completion
            if self._container_done(self.a_container):
                self.LOG.job_end(self.a_job)
                self.a_container = None
                self.a_job = None

    def _eligible_group_b(self) -> bool:
        # eligible only while memcached is on a single core (core 0)
        return self.memcached_cores == [0]

    def _start_next_group_b(self) -> None:
        if not self.group_b:
            return
        self.b_job = self.group_b.pop(0)

        # thread / cpuset choices per spec
        if self.b_job in (Job.BARNES, Job.BLACKSCHOLES):
            threads = 2
            cpuset = "1,2"  # only safe because we will pause whenever memcached expands
        else:
            threads = 1
            cpuset = "1"

        self.b_container = self._start_job(self.b_job, cpuset=cpuset, threads=threads)

    def _step_group_b(self) -> None:
        if self.b_container is None and self.group_b and self._eligible_group_b():
            self._start_next_group_b()

        if self.b_container is None or self.b_job is None:
            return

        # pause/unpause based on eligibility
        if self._eligible_group_b():
            self._unpause(self.b_job, self.b_container)
        else:
            self._pause(self.b_job, self.b_container)

        # completion check (even if paused, it can be finished earlier)
        if self._container_done(self.b_container):
            self.LOG.job_end(self.b_job)
            self.b_container = None
            self.b_job = None

    def _enter_finish_mode_if_needed(self) -> None:
        if self.finish_mode:
            return

        a_done = (not self.group_a) and (self.a_container is None)
        b_done = (not self.group_b) and (self.b_container is None)

        if a_done or b_done:
            self.finish_mode = True

            # If group B is running (maybe paused), stop it and re-queue remaining work to finish on 2,3
            if self.b_container is not None and self.b_job is not None:
                # we keep partial progress by leaving it running; but changing cores may be simpler:
                # policy says finish remaining jobs from the other group on 2,3.
                # We'll kill the opportunistic container and restart that job on 2,3 to avoid mixed core usage.
                try:
                    self.b_container.kill()
                except Exception:
                    pass
                try:
                    self.b_container.remove(force=True)
                except Exception:
                    pass
                # Put current job back at the front
                self.group_b.insert(0, self.b_job)
                self.b_container = None
                self.b_job = None

            # If group A is done, we'll run remaining B on 2,3. If B is done, A already uses 2,3.

    def _step_finish_mode(self) -> None:
        # Finish all remaining jobs sequentially on cores 2,3 (with the same "restrict to 3 if memcached uses 3 cores")
        # We reuse group A runner (a_container/a_job) for whichever jobs remain.
        if self.a_container is None and self.a_job is None:
            if self.group_a:
                # continue group A as usual
                self._step_group_a()
                return

            if self.group_b:
                # run next group B job on 2,3 (2 threads for speed; radix can run as splash2x)
                job = self.group_b.pop(0)
                self.a_job = job
                cpuset = self._desired_cpuset_group_a()
                self.a_container = self._start_job(job, cpuset=cpuset, threads=2)
                return

        # if something is running in a_container, keep updating cpuset and completion
        self._step_group_a()

    def run(self) -> None:
        # cleanup prior scheduler containers
        self._cleanup_old()

        # prime psutil cpu% sampling
        psutil.cpu_percent(interval=None, percpu=True)
        sleep(self.SAMPLE_INTERVAL_S)

        # main loop
        try:
            while True:
                # 1) memcached resizing
                sm = self._smoothed_core_utils_012()
                desired = self._decide_memcached_cores(sm)
                if desired != self.memcached_cores:
                    self._apply_memcached_cores(desired)

                # 2) scheduling
                if not self.finish_mode:
                    self._step_group_a()
                    self._step_group_b()
                    self._enter_finish_mode_if_needed()
                else:
                    self._step_finish_mode()

                # 3) exit condition: all jobs done
                all_done = (not self.group_a) and (self.a_container is None) and (not self.group_b) and (self.b_container is None)
                if all_done:
                    break

                sleep(self.SAMPLE_INTERVAL_S)

        finally:
            # end logs
            self.LOG.job_end(Job.MEMCACHED)
            self.LOG.end()


if __name__ == "__main__":
    SchedulerController().run()
