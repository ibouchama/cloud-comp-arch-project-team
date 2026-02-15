"""
OpenEvolve evaluator for the Part 3 scheduling policy.

This evaluator:
1. Loads the evolved scheduling policy (get_schedule())
2. Validates the schedule (all 7 jobs present, no OOM-prone configs)
3. Deploys memcached and batch jobs on the real K8s cluster
4. Monitors job completions and dynamically launches queued jobs
5. Collects mcperf latency measurements
6. Computes a score: higher = better (low makespan + SLO compliance)

PREREQUISITES:
- kubectl configured for your Part 3 cluster
- SSH access to client-measure node (for mcperf)
- mcperf agents running on client-agent-a and client-agent-b
- Environment variables set (see below)

ENVIRONMENT VARIABLES:
  MEASURE_EXTERNAL_IP  - External IP of client-measure node (for SSH)
  AGENT_A_EXTERNAL_IP  - External IP of client-agent-a (for SSH)
  AGENT_B_EXTERNAL_IP  - External IP of client-agent-b (for SSH)
  AGENT_A_INTERNAL_IP  - Internal IP of client-agent-a (for mcperf -a flag)
  AGENT_B_INTERNAL_IP  - Internal IP of client-agent-b (for mcperf -a flag)
  SSH_USER             - SSH username (default: ubuntu)
  SSH_KEY_PATH         - Path to SSH private key (default: ~/.ssh/cloud-computing)
  MCPERF_PATH          - Path to mcperf binary on nodes (default: ~/memcache-perf-dynamic/mcperf)

NOTE: Part 3 requires the *dynamic* version of mcperf:
  git clone https://github.com/eth-easl/memcache-perf-dynamic.git
  cd memcache-perf-dynamic && make
"""

import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import traceback

from openevolve.evaluation_result import EvaluationResult


# ============================================================
# LOAD .env FILE (if present)
# ============================================================
# OpenEvolve may not inherit our shell's environment, so explicitly
# load the .env file from the same directory as this evaluator.
_env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
if os.path.exists(_env_path):
    with open(_env_path) as _f:
        for _line in _f:
            _line = _line.strip()
            if _line and not _line.startswith("#") and "=" in _line:
                _key, _val = _line.split("=", 1)
                _key = _key.strip()
                _val = _val.strip().strip('"').strip("'")
                if _key and _val:
                    os.environ[_key] = _val  # Always override with .env values


# ============================================================
# CONFIGURATION
# ============================================================
# External IPs (for SSH access)
MEASURE_EXTERNAL_IP = os.environ.get("MEASURE_EXTERNAL_IP", "")
AGENT_A_EXTERNAL_IP = os.environ.get("AGENT_A_EXTERNAL_IP", "")
AGENT_B_EXTERNAL_IP = os.environ.get("AGENT_B_EXTERNAL_IP", "")
# Internal IPs (for mcperf -a flag)
AGENT_A_INTERNAL_IP = os.environ.get("AGENT_A_INTERNAL_IP", "")
AGENT_B_INTERNAL_IP = os.environ.get("AGENT_B_INTERNAL_IP", "")
SSH_USER = os.environ.get("SSH_USER", "ubuntu")
SSH_KEY_PATH = os.environ.get("SSH_KEY_PATH", "~/.ssh/cloud-computing")
# Part 3 requires memcache-perf-dynamic (NOT the original memcache-perf)
MCPERF_PATH = os.environ.get("MCPERF_PATH", "~/memcache-perf-dynamic/mcperf")

# Job images
JOB_IMAGES = {
    "blackscholes": "anakli/cca:parsec_blackscholes",
    "canneal": "anakli/cca:parsec_canneal",
    "dedup": "anakli/cca:parsec_dedup",
    "ferret": "anakli/cca:parsec_ferret",
    "freqmine": "anakli/cca:parsec_freqmine",
    "radix": "anakli/cca:splash2x_radix",
    "vips": "anakli/cca:parsec_vips",
}

# PARSEC suite mapping (radix is splash2x, rest are parsec)
JOB_SUITE = {
    "blackscholes": "parsec",
    "canneal": "parsec",
    "dedup": "parsec",
    "ferret": "parsec",
    "freqmine": "parsec",
    "radix": "splash2x",
    "vips": "parsec",
}

# Node capacity (millicores)
NODE_CPU_CAPACITY = {
    "node-a-2core": 2000,
    "node-b-2core": 2000,
    "node-c-4core": 4000,
    "node-d-4core": 4000,
}

# Node memory capacity (MiB) - reduced from nominal to account for
# OS + kubelet + kube-proxy overhead (~500-700 MiB per node)
NODE_MEM_CAPACITY = {
    "node-a-2core": 15000,  # e2-highmem-2: 16 GB nominal
    "node-b-2core": 1400,   # n2-highcpu-2: 2 GB nominal (very tight!)
    "node-c-4core": 7200,   # c3-highcpu-4: 8 GB nominal
    "node-d-4core": 15000,  # n2-standard-4: 16 GB nominal
}

# Safety timeout for entire experiment (minutes)
EXPERIMENT_TIMEOUT_MIN = 45

# SLO threshold in microseconds (1ms = 1000us)
SLO_P95_US = 1000.0


# ============================================================
# HELPER FUNCTIONS
# ============================================================

def kubectl(cmd, check=True, timeout=120):
    """Run a kubectl command and return stdout."""
    result = subprocess.run(
        f"kubectl {cmd}",
        shell=True, capture_output=True, text=True, timeout=timeout,
    )
    if check and result.returncode != 0:
        raise RuntimeError(f"kubectl '{cmd}' failed: {result.stderr}")
    return result.stdout.strip()


def ssh_run(host, cmd, background=False):
    """Run a command on a remote host via SSH."""
    ssh_args = [
        "ssh", "-i", os.path.expanduser(SSH_KEY_PATH),
        "-o", "StrictHostKeyChecking=no",
        "-o", "ConnectTimeout=10",
        f"{SSH_USER}@{host}",
        cmd,
    ]
    if background:
        return subprocess.Popen(
            ssh_args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
    else:
        return subprocess.run(
            ssh_args, capture_output=True, text=True, timeout=120,
        )


def parse_mem_to_mib(mem_str):
    """Convert Kubernetes memory string to MiB."""
    mem_str = mem_str.strip()
    if mem_str.endswith("Gi"):
        return float(mem_str[:-2]) * 1024
    elif mem_str.endswith("Mi"):
        return float(mem_str[:-2])
    elif mem_str.endswith("m"):
        # millibytes, unlikely but handle
        return float(mem_str[:-1]) / (1024 * 1024)
    elif mem_str.endswith("Ki"):
        return float(mem_str[:-2]) / 1024
    else:
        return float(mem_str) / (1024 * 1024)


def parse_cpu_to_millicores(cpu_str):
    """Convert Kubernetes CPU string to millicores."""
    cpu_str = cpu_str.strip()
    if cpu_str.endswith("m"):
        return int(cpu_str[:-1])
    else:
        return int(float(cpu_str) * 1000)


# ============================================================
# CLUSTER INTERACTION
# ============================================================

def cleanup_all_jobs():
    """Delete all batch jobs and wait for cleanup."""
    for job_name in JOB_IMAGES:
        kubectl(f"delete job parsec-{job_name} --ignore-not-found", check=False)
    # Also clean up any stale pods
    kubectl("delete pods -l app=parsec --field-selector=status.phase=Failed --ignore-not-found", check=False)
    time.sleep(15)


def deploy_memcached(mc_config):
    """Deploy memcached pod on specified node. Returns the pod's internal IP."""
    node = mc_config["node"]
    threads = mc_config["threads"]
    cpu = mc_config["cpu_limit"]
    mem = mc_config.get("memory_limit", "4Gi")

    # Delete existing memcached
    kubectl("delete pod some-memcached --ignore-not-found", check=False)
    kubectl("delete svc some-memcached-11211 --ignore-not-found", check=False)
    time.sleep(10)

    manifest = f"""
apiVersion: v1
kind: Pod
metadata:
  name: some-memcached
  labels:
    app: memcached
spec:
  containers:
  - name: memcached
    image: anakli/memcached:t1
    command: ["/bin/sh"]
    args: ["-c", "./memcached -t {threads} -u memcache"]
    resources:
      requests:
        cpu: "{cpu}"
        memory: "{mem}"
      limits:
        cpu: "{cpu}"
        memory: "{mem}"
  nodeSelector:
    cca-project-nodetype: "{node}"
  restartPolicy: Never
"""
    with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
        f.write(manifest)
        tmp_path = f.name

    try:
        kubectl(f"apply -f {tmp_path}")
    finally:
        os.unlink(tmp_path)

    # Expose service
    kubectl("expose pod some-memcached --name some-memcached-11211 "
            "--type LoadBalancer --port 11211", check=False)

    # Wait for pod to be running
    for i in range(60):
        status = kubectl(
            "get pod some-memcached -o jsonpath='{.status.phase}'", check=False
        )
        if "Running" in status:
            break
        time.sleep(5)
    else:
        raise RuntimeError("Memcached pod failed to reach Running state")

    # Get internal IP
    pod_ip = kubectl("get pod some-memcached -o jsonpath='{.status.podIP}'")
    return pod_ip.strip("'")


def deploy_batch_job(job_config):
    """Deploy a single PARSEC batch job to the cluster."""
    name = job_config["name"]
    node = job_config["node"]
    threads = job_config["threads"]
    cpu = job_config["cpu"]
    mem = job_config["mem"]
    suite = JOB_SUITE[name]

    manifest = f"""
apiVersion: batch/v1
kind: Job
metadata:
  name: parsec-{name}
  labels:
    app: parsec
    benchmark: {name}
spec:
  template:
    spec:
      containers:
      - name: parsec-{name}
        image: {JOB_IMAGES[name]}
        imagePullPolicy: Always
        command: ["/bin/sh"]
        args: ["-c", "./run -a run -S {suite} -p {name} -i native -n {threads}"]
        resources:
          requests:
            cpu: "{cpu}"
            memory: "{mem}"
          limits:
            cpu: "{cpu}"
      nodeSelector:
        cca-project-nodetype: "{node}"
      restartPolicy: Never
"""
    with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
        f.write(manifest)
        tmp_path = f.name

    try:
        kubectl(f"apply -f {tmp_path}")
    finally:
        os.unlink(tmp_path)


def get_precise_job_times():
    """
    Get precise job start/finish times from Kubernetes pod metadata.
    Same approach as get_time.py from the project instructions.

    Returns:
        dict with 'job_times' (name -> {start, finish, duration}),
        'makespan' (max finish - min start), or None on error.
    """
    try:
        output = kubectl("get pods -o json", check=True, timeout=30)
        pods = json.loads(output)
    except Exception:
        return None

    time_format = "%Y-%m-%dT%H:%M:%SZ"
    from datetime import datetime

    job_times = {}
    start_times = []
    finish_times = []

    for item in pods.get("items", []):
        try:
            name = item["status"]["containerStatuses"][0]["name"]
            if name == "memcached":
                continue
            terminated = item["status"]["containerStatuses"][0]["state"]["terminated"]
            start = datetime.strptime(terminated["startedAt"], time_format)
            finish = datetime.strptime(terminated["finishedAt"], time_format)
            duration = (finish - start).total_seconds()
            job_times[name.replace("parsec-", "")] = {
                "start": start.isoformat(),
                "finish": finish.isoformat(),
                "duration": duration,
            }
            start_times.append(start)
            finish_times.append(finish)
        except (KeyError, IndexError, ValueError):
            continue

    if not start_times or not finish_times:
        return None

    makespan = (max(finish_times) - min(start_times)).total_seconds()
    return {"job_times": job_times, "makespan": makespan}


def get_job_status(job_name):
    """Returns 'running', 'completed', 'failed', or 'pending'."""
    try:
        output = kubectl(f"get job parsec-{job_name} -o json", check=False)
        if not output:
            return "pending"
        data = json.loads(output)
        conditions = data.get("status", {}).get("conditions", [])
        for cond in conditions:
            if cond["type"] == "Complete" and cond["status"] == "True":
                return "completed"
            if cond["type"] == "Failed" and cond["status"] == "True":
                return "failed"
        if data.get("status", {}).get("active", 0) > 0:
            return "running"
        return "pending"
    except (json.JSONDecodeError, KeyError):
        return "pending"


# ============================================================
# MCPERF MANAGEMENT
# ============================================================

def kill_remote_mcperf(host):
    """Kill any existing mcperf processes on a remote host."""
    ssh_run(host, "pkill -f mcperf || true")


def start_mcperf_agents():
    """Start mcperf agents on the agent nodes as detached remote processes.

    Uses nohup + stdin redirect + disown to fully detach the process so it
    survives SSH disconnection. This is critical because SSH via subprocess
    will kill backgrounded processes when the connection closes unless they
    are properly detached.

    Per Part 3 instructions:
    - client-agent-a: ./mcperf -T 2 -A
    - client-agent-b: ./mcperf -T 4 -A
    """
    # Kill any stale mcperf from previous runs
    kill_remote_mcperf(AGENT_A_EXTERNAL_IP)
    kill_remote_mcperf(AGENT_B_EXTERNAL_IP)
    kill_remote_mcperf(MEASURE_EXTERNAL_IP)
    time.sleep(2)

    # Start agents as fully detached processes
    # Key: </dev/null prevents process from trying to read SSH stdin
    #       disown removes process from shell job table
    #       sleep 1 gives the process time to start before SSH exits
    agent_a_cmd = (
        f"nohup {MCPERF_PATH} -T 2 -A </dev/null > /tmp/mcperf_agent.log 2>&1 & "
        f"disown; sleep 1"
    )
    agent_b_cmd = (
        f"nohup {MCPERF_PATH} -T 4 -A </dev/null > /tmp/mcperf_agent.log 2>&1 & "
        f"disown; sleep 1"
    )

    print(f"    agent-a ({AGENT_A_EXTERNAL_IP}): starting mcperf -T 2 -A")
    result_a = ssh_run(AGENT_A_EXTERNAL_IP, agent_a_cmd)
    if result_a.returncode != 0:
        print(f"    agent-a SSH stderr: {result_a.stderr.strip()}")

    print(f"    agent-b ({AGENT_B_EXTERNAL_IP}): starting mcperf -T 4 -A")
    result_b = ssh_run(AGENT_B_EXTERNAL_IP, agent_b_cmd)
    if result_b.returncode != 0:
        print(f"    agent-b SSH stderr: {result_b.stderr.strip()}")

    time.sleep(3)

    # Verify agents are running
    check_a = ssh_run(AGENT_A_EXTERNAL_IP, "pgrep -f mcperf")
    check_b = ssh_run(AGENT_B_EXTERNAL_IP, "pgrep -f mcperf")
    if check_a.returncode != 0:
        # Try to get diagnostic info
        log_a = ssh_run(AGENT_A_EXTERNAL_IP, "cat /tmp/mcperf_agent.log 2>/dev/null || echo '(no log)'")
        print(f"  [!] WARNING: mcperf agent-a failed to start")
        print(f"      Log: {log_a.stdout.strip()[:200]}")
    else:
        print(f"    agent-a running (PID: {check_a.stdout.strip()})")

    if check_b.returncode != 0:
        log_b = ssh_run(AGENT_B_EXTERNAL_IP, "cat /tmp/mcperf_agent.log 2>/dev/null || echo '(no log)'")
        print(f"  [!] WARNING: mcperf agent-b failed to start")
        print(f"      Log: {log_b.stdout.strip()[:200]}")
    else:
        print(f"    agent-b running (PID: {check_b.stdout.strip()})")


def load_memcached_data(memcached_ip):
    """Load initial data into memcached."""
    ssh_run(MEASURE_EXTERNAL_IP, f"{MCPERF_PATH} -s {memcached_ip} --loadonly")
    time.sleep(5)


def start_mcperf_measurement(memcached_ip):
    """Start mcperf measurement as a detached remote process.

    Per Part 3 instructions, the exact command is:
      ./mcperf -s MEMCACHED_IP -a AGENT_A_INTERNAL -a AGENT_B_INTERNAL \
        --noload -T 6 -C 4 -D 4 -Q 1000 -c 4 -t 10 --scan 30000:30500:5

    Output is written directly to /tmp/mcperf_output.txt on the remote host.
    Uses nohup + stdin redirect + disown for proper SSH detachment.
    """
    # Clean previous output file
    ssh_run(MEASURE_EXTERNAL_IP, "rm -f /tmp/mcperf_output.txt")

    cmd = (
        f"nohup {MCPERF_PATH} -s {memcached_ip} "
        f"-a {AGENT_A_INTERNAL_IP} -a {AGENT_B_INTERNAL_IP} "
        f"--noload -T 6 -C 4 -D 4 -Q 1000 -c 4 -t 10 "
        f"--scan 30000:30500:5 </dev/null > /tmp/mcperf_output.txt 2>&1 & "
        f"disown; sleep 1"
    )
    print(f"    measure ({MEASURE_EXTERNAL_IP}): starting mcperf measurement -> {memcached_ip}")
    result = ssh_run(MEASURE_EXTERNAL_IP, cmd)
    if result.returncode != 0:
        print(f"    measure SSH stderr: {result.stderr.strip()}")
    time.sleep(2)

    # Verify measurement is running
    check = ssh_run(MEASURE_EXTERNAL_IP, "pgrep -f mcperf")
    if check.returncode != 0:
        log = ssh_run(MEASURE_EXTERNAL_IP, "cat /tmp/mcperf_output.txt 2>/dev/null || echo '(no output)'")
        print(f"  [!] WARNING: mcperf measurement failed to start")
        print(f"      Log: {log.stdout.strip()[:200]}")
    else:
        print(f"    measurement running (PID: {check.stdout.strip()})")


def stop_all_mcperf():
    """Kill all mcperf processes on all client nodes."""
    kill_remote_mcperf(MEASURE_EXTERNAL_IP)
    kill_remote_mcperf(AGENT_A_EXTERNAL_IP)
    kill_remote_mcperf(AGENT_B_EXTERNAL_IP)


def collect_mcperf_output():
    """Fetch mcperf output from the remote measurement node."""
    result = ssh_run(MEASURE_EXTERNAL_IP, "cat /tmp/mcperf_output.txt")
    if result.returncode == 0:
        return result.stdout
    return ""


def parse_mcperf_output(raw_output):
    """
    Parse mcperf-dynamic output to extract p95 latency values (in microseconds).

    Column layout (0-indexed, whitespace-separated):
    0=type 1=avg 2=std 3=min 4=p5 5=p10 6=p50 7=p67 8=p75 9=p80
    10=p85 11=p90 12=p95 13=p99 14=p999 15=p9999 16=QPS 17=target
    18=ts_start 19=ts_end

    All latency values are in MICROSECONDS. SLO = 1ms = 1000 us.
    """
    p95_values = []
    qps_values = []
    for line in raw_output.strip().split("\n"):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) >= 20 and parts[0] in ("read", "write"):
            try:
                p95 = float(parts[12])   # p95 latency in microseconds
                qps = float(parts[16])   # actual measured QPS
                p95_values.append(p95)
                qps_values.append(qps)
            except (ValueError, IndexError):
                continue
    return p95_values, qps_values


# ============================================================
# SCHEDULE VALIDATION
# ============================================================

def validate_schedule(schedule):
    """
    Validate the evolved schedule. Returns (is_valid, error_message).
    Checks:
    - All 7 jobs are present
    - No duplicate jobs
    - Nodes are valid
    - Memory doesn't exceed node capacity
    - CPU doesn't exceed node capacity per job
    """
    required_jobs = set(JOB_IMAGES.keys())

    # Check memcached config
    mc = schedule.get("memcached")
    if not mc:
        return False, "Missing memcached configuration"
    if mc.get("node") not in NODE_CPU_CAPACITY:
        return False, f"Invalid memcached node: {mc.get('node')}"

    # Check jobs
    jobs = schedule.get("jobs", [])
    job_names = [j["name"] for j in jobs]

    if set(job_names) != required_jobs:
        missing = required_jobs - set(job_names)
        extra = set(job_names) - required_jobs
        return False, f"Job mismatch. Missing: {missing}, Extra: {extra}"

    if len(job_names) != len(set(job_names)):
        return False, "Duplicate job names detected"

    for job in jobs:
        node = job.get("node")
        if node not in NODE_CPU_CAPACITY:
            return False, f"Invalid node '{node}' for job '{job['name']}'"

        cpu_m = parse_cpu_to_millicores(job.get("cpu", "0m"))
        if cpu_m > NODE_CPU_CAPACITY[node]:
            return False, (
                f"Job '{job['name']}' requests {cpu_m}m CPU but "
                f"node '{node}' only has {NODE_CPU_CAPACITY[node]}m"
            )

        mem_mib = parse_mem_to_mib(job.get("mem", "0Mi"))
        if mem_mib > NODE_MEM_CAPACITY[node]:
            return False, (
                f"Job '{job['name']}' requests {mem_mib:.0f} MiB but "
                f"node '{node}' only has {NODE_MEM_CAPACITY[node]} MiB"
            )

    return True, ""


# ============================================================
# DYNAMIC SCHEDULER (executes the evolved schedule)
# ============================================================

def execute_schedule(schedule):
    """
    Execute the scheduling policy on the cluster.
    Launches jobs in priority order, respecting node capacity.
    When a job finishes, launches the next queued job if resources allow.

    Returns:
        dict with makespan, job completion times, and any failures
    """
    mc = schedule["memcached"]
    jobs_queue = list(schedule["jobs"])  # Copy the ordered list

    # Track node resource usage (millicores)
    node_cpu_used = {node: 0 for node in NODE_CPU_CAPACITY}
    node_mem_used = {node: 0 for node in NODE_MEM_CAPACITY}

    # Reserve resources for memcached
    mc_cpu = parse_cpu_to_millicores(mc["cpu_limit"])
    mc_mem = parse_mem_to_mib(mc.get("memory_limit", "4Gi"))
    node_cpu_used[mc["node"]] += mc_cpu
    node_mem_used[mc["node"]] += mc_mem

    active_jobs = {}  # name -> job_config
    completed_jobs = {}  # name -> completion_time
    failed_jobs = {}  # name -> failure_time

    start_time = time.time()
    timeout = EXPERIMENT_TIMEOUT_MIN * 60

    while len(completed_jobs) + len(failed_jobs) < 7:
        elapsed = time.time() - start_time
        if elapsed > timeout:
            break

        # Try to launch queued jobs that fit
        still_queued = []
        for job in jobs_queue:
            node = job["node"]
            cpu_needed = parse_cpu_to_millicores(job["cpu"])
            mem_needed = parse_mem_to_mib(job["mem"])

            cpu_avail = NODE_CPU_CAPACITY[node] - node_cpu_used[node]
            mem_avail = NODE_MEM_CAPACITY[node] - node_mem_used[node]

            if cpu_needed <= cpu_avail and mem_needed <= mem_avail:
                # Launch this job
                deploy_batch_job(job)
                active_jobs[job["name"]] = job
                node_cpu_used[node] += cpu_needed
                node_mem_used[node] += mem_needed
                print(f"  [+] Launched {job['name']} on {node} "
                      f"({cpu_needed}m CPU, {mem_needed:.0f}Mi mem)")
            else:
                still_queued.append(job)

        jobs_queue = still_queued

        # Check status of active jobs
        for job_name in list(active_jobs.keys()):
            status = get_job_status(job_name)
            if status == "completed":
                job = active_jobs.pop(job_name)
                completed_jobs[job_name] = time.time() - start_time
                node = job["node"]
                node_cpu_used[node] -= parse_cpu_to_millicores(job["cpu"])
                node_mem_used[node] -= parse_mem_to_mib(job["mem"])
                print(f"  [v] {job_name} completed at {completed_jobs[job_name]:.0f}s")

            elif status == "failed":
                job = active_jobs.pop(job_name)
                failed_jobs[job_name] = time.time() - start_time
                node = job["node"]
                node_cpu_used[node] -= parse_cpu_to_millicores(job["cpu"])
                node_mem_used[node] -= parse_mem_to_mib(job["mem"])
                print(f"  [X] {job_name} FAILED at {failed_jobs[job_name]:.0f}s")

        time.sleep(10)

    makespan = time.time() - start_time
    return {
        "makespan": makespan,
        "completed": completed_jobs,
        "failed": failed_jobs,
        "timed_out": len(completed_jobs) + len(failed_jobs) < 7,
    }


# ============================================================
# SCORING FUNCTION
# ============================================================

def compute_score(exec_result, p95_values, qps_values):
    """
    Compute the final score for this scheduling policy.

    Returns (metrics, artifacts) where:
    - metrics: dict[str, float] with all numeric values (required by OpenEvolve)
    - artifacts: dict[str, str] with detailed text feedback for the LLM

    Score breakdown:
    - Base: 100 * (1 - makespan / max_expected_makespan)
    - Penalty: -200 per failed job
    - Penalty: -50 per SLO violation window
    - Bonus: +10 for zero SLO violations
    """
    makespan = exec_result["makespan"]
    num_completed = len(exec_result["completed"])
    num_failed = len(exec_result["failed"])
    timed_out = exec_result["timed_out"]
    failed_list = list(exec_result["failed"].keys())
    completed_list = list(exec_result["completed"].keys())

    # Max expected makespan: 30 minutes
    MAX_MAKESPAN = 1800.0

    # Build detailed feedback for the LLM
    feedback_lines = []
    feedback_lines.append(f"Makespan: {makespan:.0f}s")
    feedback_lines.append(f"Completed: {num_completed}/7 jobs: {completed_list}")
    if failed_list:
        feedback_lines.append(f"FAILED jobs: {failed_list}")
    if timed_out:
        feedback_lines.append("TIMED OUT before all jobs finished")

    # --- Hard constraint: all jobs must complete ---
    if num_completed < 7 or timed_out:
        completion_penalty = -200 * (7 - num_completed)
        if timed_out:
            completion_penalty -= 500
        feedback_lines.append(f"Score: {completion_penalty} (heavy penalty for incomplete jobs)")
        feedback_lines.append("FIX: Ensure all jobs have enough memory for their node and can run to completion.")

        metrics = {
            "combined_score": float(completion_penalty),
            "makespan": makespan,
            "completed_jobs": float(num_completed),
            "failed_jobs": float(num_failed),
            "timed_out": 1.0 if timed_out else 0.0,
        }
        artifacts = {"llm_feedback": "\n".join(feedback_lines)}
        return metrics, artifacts

    # --- Makespan score: lower is better ---
    makespan_score = 100.0 * max(0, 1.0 - makespan / MAX_MAKESPAN)

    # --- SLO compliance ---
    if p95_values:
        slo_violations = sum(1 for v in p95_values if v > SLO_P95_US)
        max_p95 = max(p95_values)
        avg_p95 = sum(p95_values) / len(p95_values)
        violation_ratio = slo_violations / len(p95_values)
    else:
        slo_violations = 0
        max_p95 = 0.0
        avg_p95 = 0.0
        violation_ratio = 0.0

    if slo_violations > 0:
        slo_penalty = -50 * violation_ratio - 10 * (max_p95 / SLO_P95_US)
    else:
        slo_penalty = 10.0  # Bonus for perfect SLO

    total_score = makespan_score + slo_penalty

    feedback_lines.append(f"Makespan score: {makespan_score:.1f}/100 (lower makespan = higher score)")
    feedback_lines.append(f"SLO penalty: {slo_penalty:.1f} ({'BONUS - no violations!' if slo_violations == 0 else f'{slo_violations} violations'})")
    feedback_lines.append(f"p95 latency: avg={avg_p95:.1f}us, max={max_p95:.1f}us (SLO: <{SLO_P95_US}us)")
    feedback_lines.append(f"Total score: {total_score:.2f}")
    feedback_lines.append("")
    feedback_lines.append("TIPS: To improve score, reduce makespan by better parallelizing jobs across nodes.")
    feedback_lines.append("Keep memcached isolated from memory-bandwidth-heavy jobs to avoid SLO violations.")

    # Job completion timeline
    if exec_result["completed"]:
        feedback_lines.append("\nJob completion timeline:")
        for name, t in sorted(exec_result["completed"].items(), key=lambda x: x[1]):
            feedback_lines.append(f"  {name}: {t:.0f}s")

    metrics = {
        "combined_score": total_score,
        "makespan": makespan,
        "makespan_score": makespan_score,
        "slo_penalty": slo_penalty,
        "completed_jobs": float(num_completed),
        "failed_jobs": float(num_failed),
        "max_p95_us": max_p95,
        "avg_p95_us": avg_p95,
        "slo_violations": float(slo_violations),
        "total_measurements": float(len(p95_values)),
    }
    artifacts = {"llm_feedback": "\n".join(feedback_lines)}
    return metrics, artifacts


# ============================================================
# MAIN EVALUATOR ENTRY POINT
# ============================================================

def evaluate(program_path: str) -> EvaluationResult:
    """
    OpenEvolve evaluator entry point.

    Args:
        program_path: Path to the evolved initial_scheduler.py

    Returns:
        EvaluationResult with numeric metrics and text artifacts for LLM feedback.
    """
    print(f"\n{'='*60}")
    print(f"Evaluating: {program_path}")
    print(f"{'='*60}")

    # --- Diagnostic: verify environment variables are loaded ---
    if not MEASURE_EXTERNAL_IP or not AGENT_A_EXTERNAL_IP or not AGENT_B_EXTERNAL_IP:
        print(f"  [!] CRITICAL: Missing IP env vars!")
        print(f"      MEASURE_EXTERNAL_IP={MEASURE_EXTERNAL_IP!r}")
        print(f"      AGENT_A_EXTERNAL_IP={AGENT_A_EXTERNAL_IP!r}")
        print(f"      AGENT_B_EXTERNAL_IP={AGENT_B_EXTERNAL_IP!r}")
        print(f"      .env path checked: {_env_path}")
        return EvaluationResult(
            metrics={"combined_score": -10000.0},
            artifacts={"llm_feedback": "Missing IP environment variables. Cannot reach cluster."},
        )

    # --- 1. Load evolved schedule ---
    try:
        spec = importlib.util.spec_from_file_location("evolved_sched", program_path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        schedule = module.get_schedule()
    except Exception as e:
        print(f"  [!] Failed to load schedule: {e}")
        return EvaluationResult(
            metrics={"combined_score": -10000.0},
            artifacts={"llm_feedback": f"Failed to load schedule: {e}. Fix syntax errors."},
        )

    # --- 2. Validate schedule ---
    is_valid, error_msg = validate_schedule(schedule)
    if not is_valid:
        print(f"  [!] Invalid schedule: {error_msg}")
        return EvaluationResult(
            metrics={"combined_score": -5000.0},
            artifacts={"llm_feedback": f"Invalid schedule: {error_msg}. Fix the constraint violation."},
        )

    print(f"  Memcached: {schedule['memcached']['node']} "
          f"({schedule['memcached']['cpu_limit']} CPU, "
          f"{schedule['memcached']['threads']} threads)")
    for j in schedule["jobs"]:
        print(f"  Job {j['name']:15s} -> {j['node']:15s} "
              f"({j['threads']} threads, {j['cpu']} CPU, {j['mem']} mem)")

    try:
        # --- 3. Clean up previous run ---
        print("\n  Cleaning up previous jobs...")
        cleanup_all_jobs()

        # --- 4. Deploy memcached ---
        print("  Deploying memcached...")
        memcached_ip = deploy_memcached(schedule["memcached"])
        print(f"  Memcached running at {memcached_ip}")

        # --- 5. Start mcperf ---
        print("  Loading memcached data...")
        load_memcached_data(memcached_ip)

        print("  Starting mcperf agents (detached)...")
        start_mcperf_agents()

        print("  Starting mcperf measurement (30K QPS, detached)...")
        start_mcperf_measurement(memcached_ip)
        time.sleep(15)  # Let load stabilize

        # --- 6. Execute schedule ---
        print("  Executing scheduling policy...")
        exec_result = execute_schedule(schedule)

        # --- 7. Stop mcperf and collect results ---
        print("  Stopping all mcperf processes...")
        stop_all_mcperf()

        # --- 8. Collect and parse latency measurements ---
        time.sleep(3)
        mcperf_output = collect_mcperf_output()
        p95_values, qps_values = parse_mcperf_output(mcperf_output)
        print(f"  Collected {len(p95_values)} latency measurements")
        if p95_values:
            print(f"  p95 range: {min(p95_values):.1f} - {max(p95_values):.1f} us")

        # --- 9. Get precise job times from Kubernetes ---
        precise = get_precise_job_times()
        if precise:
            exec_result["makespan"] = precise["makespan"]
            print(f"  Precise makespan (from K8s): {precise['makespan']:.0f}s")
            for name, t in sorted(precise["job_times"].items(),
                                  key=lambda x: x[1]["duration"]):
                print(f"    {name}: {t['duration']:.0f}s")

        # --- 10. Compute score ---
        metrics, artifacts = compute_score(exec_result, p95_values, qps_values)

        print(f"\n  === RESULTS ===")
        print(f"  Score:      {metrics['combined_score']:.2f}")
        print(f"  Makespan:   {metrics['makespan']:.0f}s")
        print(f"  Completed:  {metrics.get('completed_jobs', 0):.0f}/7")
        if metrics.get("slo_violations", 0) > 0:
            print(f"  SLO violations: {metrics['slo_violations']:.0f}/{metrics.get('total_measurements', 0):.0f}")
        print(f"{'='*60}\n")

        return EvaluationResult(metrics=metrics, artifacts=artifacts)

    except Exception as e:
        traceback.print_exc()
        return EvaluationResult(
            metrics={"combined_score": -10000.0},
            artifacts={"llm_feedback": f"Evaluation crashed: {e}. Check resource limits and node assignments."},
        )

    finally:
        # Always clean up
        cleanup_all_jobs()
