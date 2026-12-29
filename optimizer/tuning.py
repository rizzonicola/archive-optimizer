"""Machine-based defaults that stay adjustable from the CLI and the GUI."""

from __future__ import annotations

import os

# Each job runs one single-threaded encoder plus verification. Half the
# available CPUs leaves room for the video encoder; 8 caps memory and
# staging I/O.
MAX_RECOMMENDED_JOBS = 8


def _available_cpus() -> int:
    """CPUs this process may actually run on (affinity/cpuset aware)."""
    try:
        affinity = os.sched_getaffinity(0)
    except (AttributeError, OSError):
        affinity = None
    if affinity:
        return len(affinity)
    return os.cpu_count() or 2


def recommended_jobs(cpu_count: int | None = None) -> int:
    cpu = cpu_count if cpu_count is not None else _available_cpus()
    return max(1, min(MAX_RECOMMENDED_JOBS, cpu // 2))
