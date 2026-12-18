import json
import threading
from types import SimpleNamespace

import pytest

from scripts import cloudflare_resources as resources


def test_linux_sample_reports_only_selected_values(monkeypatch, tmp_path, capsys):
    proc = tmp_path / "proc"
    group = tmp_path / "cgroup" / "runner"
    (proc / "self").mkdir(parents=True)
    group.mkdir(parents=True)
    (proc / "meminfo").write_text("MemFree: 2 kB\nMemAvailable: 100 kB\n")
    (proc / "self/status").write_text("Name: private\nVmRSS: 32 kB\n")
    (proc / "self/cgroup").write_text("0::/runner\n")
    (group / "memory.current").write_text("4096\n")
    (group / "memory.max").write_text("max\n")
    (group / "memory.events").write_text("oom 3\noom_kill 2\nprivate 4\n")
    monkeypatch.setattr(resources, "PROC", proc)
    monkeypatch.setattr(resources, "CGROUP", group.parent)
    monkeypatch.setattr(resources.os, "getloadavg", lambda: (1.5, 2, 3), raising=False)
    monkeypatch.setattr(resources.tempfile, "gettempdir", lambda: "private")
    monkeypatch.setattr(
        resources.shutil, "disk_usage", lambda p: SimpleNamespace(free=8 if p == "private" else 9)
    )
    with resources.monitor_resources():
        (group / "memory.max").write_text("8192")
    output = capsys.readouterr().out
    assert "private" not in output
    first, last = (json.loads(line)["cloudflare_resources"] for line in output.splitlines())
    assert first["mem_available_bytes"] == 102400
    assert first["process_rss_bytes"] == 32768
    assert first["load_1m"] == 1.5
    assert first["process_cpu_seconds"] >= 0
    assert first["cgroup_memory_current_bytes"] == 4096
    assert first["cgroup_memory_max_bytes"] is None
    assert last["cgroup_memory_max_bytes"] == 8192
    assert first["cgroup_oom"] == 3
    assert first["cgroup_oom_kill"] == 2
    assert first["workspace_free_bytes"] == 9
    assert first["temp_free_bytes"] == 8


def test_periodic_flush_and_stop_on_error(monkeypatch):
    events = []
    sampled = threading.Event()
    workers = []

    def record(line, *, flush):
        row = json.loads(line)["cloudflare_resources"]
        events.append((row["status"], flush))
        if row["status"] == "running":
            workers.append(threading.current_thread())
            sampled.set()

    monkeypatch.setattr(resources, "print", record, raising=False)
    with pytest.raises(ValueError, match="publication"), resources.monitor_resources(0.01):
        assert sampled.wait(2)
        raise ValueError("publication")
    assert events[0] == ("started", True)
    assert events[-1] == ("stopped", True)
    assert all(flush for _, flush in events)
    assert not workers[0].is_alive()


def test_missing_platform_metrics_and_broken_output(monkeypatch, tmp_path, capsys):
    def unavailable(*args, **kwargs):
        raise OSError("private")

    monkeypatch.setattr(resources, "PROC", tmp_path)
    monkeypatch.setattr(resources, "CGROUP", tmp_path)
    monkeypatch.delattr(resources.os, "getloadavg", raising=False)
    monkeypatch.setattr(resources.shutil, "disk_usage", unavailable)
    with resources.monitor_resources():
        pass
    output = capsys.readouterr().out
    assert "private" not in output
    row = json.loads(output.splitlines()[0])["cloudflare_resources"]
    for key in ("load_1m", "process_rss_bytes", "workspace_free_bytes", "cgroup_oom"):
        assert row[key] is None
    monkeypatch.setattr(resources, "print", unavailable, raising=False)
    with pytest.raises(ValueError, match="cleanup"), resources.monitor_resources():
        raise ValueError("cleanup")
