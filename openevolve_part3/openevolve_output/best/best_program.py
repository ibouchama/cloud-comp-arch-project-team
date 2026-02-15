"""
Scheduling policy for co-scheduling memcached and 7 PARSEC batch jobs
on a heterogeneous Kubernetes cluster.

OpenEvolve will evolve this file to minimize batch job makespan
while maintaining memcached p95 latency < 1ms (1000us) at 30K QPS.

=== CLUSTER NODES ===
- node-a-2core: e2-highmem-2 (2 vCPUs, 16 GB RAM) - high memory, good for memory-hungry workloads
- node-b-2core: n2-highcpu-2 (2 vCPUs,  2 GB RAM, ~1.4 GB allocatable) - high CPU, very low memory (OOM risk!)
- node-c-4core: c3-highcpu-4 (4 vCPUs,  8 GB RAM) - high CPU, SSD storage
- node-d-4core: n2-standard-4 (4 vCPUs, 16 GB RAM) - balanced CPU/memory

Total cluster: 12 vCPUs, ~42 GB RAM across 4 nodes.
Kubernetes overhead: ~0.5 vCPU per node, so ~10 usable vCPUs.

=== BATCH JOB CHARACTERISTICS (from Part 2) ===
- blackscholes: CPU-bound, scales well with threads, low memory (~1 GB), fast
- canneal:      Memory-intensive, moderate scaling, needs ~4-8 GB RAM, medium runtime
- dedup:        Memory-intensive, poor thread scaling, needs ~4-8 GB RAM, medium runtime
- ferret:       CPU+IO bound, moderate scaling, needs ~2-4 GB RAM, long runtime
- freqmine:     CPU-bound, good scaling, needs ~2-4 GB RAM, long runtime
- radix:        CPU-bound, good scaling, very low memory (~512 MB), very fast
- vips:         CPU+IO bound, good scaling, low memory (~1-2 GB), medium runtime

=== CONSTRAINTS ===
1. Memcached p95 latency must stay < 1ms (1000 us) at 30K QPS
2. All 7 batch jobs must complete successfully (no OOM crashes)
3. Maximize resource utilization at all times
4. Use native dataset size for all batch jobs

=== STRATEGY NOTES ===
- Memcached is latency-sensitive: isolate from memory-bandwidth-heavy jobs
- node-b-2core has only 2GB RAM: only schedule low-memory jobs there
- Launch fast jobs first to free resources quickly
- Collocate memcached with low-interference jobs
- Schedule memory-heavy jobs (canneal, dedup) on high-memory nodes (a, d)
"""


def get_schedule():
    """
    Returns the scheduling configuration.

    The evaluator will launch jobs in order, respecting node capacity.
    When a job finishes and frees resources, the next queued job for
    that node (or any node with capacity) is launched.

    Returns:
        dict with keys:
        - "memcached": dict with node, cpu_limit, memory_limit, threads
        - "jobs": list of dicts, each with name, node, threads, cpu, mem
          Jobs are ordered by launch priority (first = launched first).
    """

    return {
        "memcached": {
            "node": "node-b-2core",
            "cpu_limit": "500m",
            "memory_limit": "256Mi",
            "threads": 1,
        },
        "jobs": [
            # ALL jobs launch concurrently. CPU requests are sized so all
            # colocated jobs fit within the node's allocatable CPU.
            # The Linux scheduler time-slices threads across available cores.

            # node-a-2core (2 cores, 16GB): canneal alone (critical path ~190s)
            # Isolate canneal to minimize interference
            {
                "name": "canneal",
                "node": "node-a-2core",
                "threads": 2,
                "cpu": "1600m",  # Reduced CPU request to allow more headroom
                "mem": "4Gi",
            },
            # node-b-2core (2 cores, 2GB): dedup + memcached
            # dedup has least impact on memcached latency
            {
                "name": "dedup",
                "node": "node-b-2core",
                "threads": 2,
                "cpu": "1000m",  # Reduced CPU request to allow more resource sharing
                "mem": "1Gi",
            },
            # node-c-4core (4 cores, 8GB): ferret + blackscholes + vips (all concurrent)
            # 1200+1200+1200 = 3600m < 4000m allocatable
            {
                "name": "ferret",
                "node": "node-c-4core",
                "threads": 4,
                "cpu": "1200m",
                "mem": "2Gi",
            },
            {
                "name": "blackscholes",
                "node": "node-c-4core",
                "threads": 4,
                "cpu": "1200m",
                "mem": "1Gi",
            },
            {
                "name": "vips",
                "node": "node-c-4core",
                "threads": 4,
                "cpu": "1200m",
                "mem": "2Gi",
            },
            # node-d-4core (4 cores, 16GB): freqmine + radix (concurrent)
            # Adjusted CPU requests for better resource usage
            {
                "name": "freqmine",
                "node": "node-d-4core",
                "threads": 4,
                "cpu": "2300m",  # Reduced to allow more balanced load
                "mem": "4Gi",
            },
            {
                "name": "radix",
                "node": "node-d-4core",
                "threads": 4,
                "cpu": "1700m",  # Increased slightly for better performance
                "mem": "1Gi",
            },
        ],
    }
