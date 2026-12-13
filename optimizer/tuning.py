"""Machine-based defaults that stay adjustable from the CLI and the GUI."""

from __future__ import annotations

import os

# Each job runs one single-threaded encoder plus verification. Half the logical
# CPUs leaves room for the video encoder; 8 caps memory and staging I/O.
MAX_RECOMMENDED_JOBS = 8


def recommended_jobs(cpu_count: int | None = None) -> int:
    cpu = cpu_count if cpu_count is not None else (os.cpu_count() or 2)
    return max(1, min(MAX_RECOMMENDED_JOBS, cpu // 2))
