"""Best-effort runner telemetry for Cloudflare publication and cleanup."""

import json
import math
import os
import shutil
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

PROC = Path("/proc")
CGROUP = Path("/sys/fs/cgroup")


def _lines(path: Path) -> list[str]:
    with suppress(OSError, UnicodeError):
        return path.read_text(encoding="ascii").splitlines()
    return []


def _number(lines: list[str], prefix: str = "", scale: int = 1) -> int | None:
    for line in lines:
        if line.startswith(prefix):
            with suppress(IndexError, ValueError):
                return int(line[len(prefix) :].split()[0]) * scale
    return None


def _memory_group() -> Path:
    # A container may expose its own cgroup directly at the mount root.
    for line in _lines(PROC / "self/cgroup"):
        if line.startswith("0::/"):
            relative = Path(line[3:].lstrip("/"))
            if ".." not in relative.parts and not relative.anchor:
                candidate = CGROUP / relative
                with suppress(OSError):
                    if (candidate / "memory.current").is_file():
                        return candidate
    return CGROUP


def _sample() -> dict[str, float | None]:
    group = _memory_group()
    events = _lines(group / "memory.events")
    load = workspace = temp = None
    with suppress(AttributeError, OSError):
        load = os.getloadavg()[0]
    with suppress(OSError):
        workspace = shutil.disk_usage(".").free
    with suppress(OSError):
        temp = shutil.disk_usage(tempfile.gettempdir()).free
    return {
        "mem_available_bytes": _number(_lines(PROC / "meminfo"), "MemAvailable:", 1024),
        "process_rss_bytes": _number(_lines(PROC / "self/status"), "VmRSS:", 1024),
        "process_cpu_seconds": round(time.process_time(), 3),
        "load_1m": load,
        "cgroup_memory_current_bytes": _number(_lines(group / "memory.current")),
        "cgroup_memory_max_bytes": _number(_lines(group / "memory.max")),
        "cgroup_oom": _number(events, "oom "),
        "cgroup_oom_kill": _number(events, "oom_kill "),
        "workspace_free_bytes": workspace,
        "temp_free_bytes": temp,
    }


@contextmanager
def monitor_resources(interval_seconds: float = 10.0) -> Iterator[None]:
    """Emit flushed JSON at both boundaries and periodically, without a job deadline."""
    if not math.isfinite(interval_seconds) or not 0 < interval_seconds <= threading.TIMEOUT_MAX:
        raise ValueError("Invalid resource sampling interval")
    started = time.monotonic()
    stop = threading.Event()

    def emit(status: str) -> None:
        # A broken output pipe or unsupported probe must not interrupt publication.
        with suppress(Exception):
            event = {
                "status": status,
                "elapsed_seconds": round(time.monotonic() - started, 3),
                **_sample(),
            }
            print(json.dumps({"cloudflare_resources": event}), flush=True)

    def report() -> None:
        while not stop.wait(interval_seconds):
            emit("running")

    emit("started")
    worker = threading.Thread(target=report, name="cloudflare-resources", daemon=True)
    with suppress(RuntimeError, OSError):
        worker.start()
    try:
        yield
    finally:
        stop.set()
        if worker.is_alive():
            worker.join()
        emit("stopped")
