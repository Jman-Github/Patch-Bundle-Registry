import json
import multiprocessing
import os
import sys
from collections import Counter
from contextlib import contextmanager
from types import SimpleNamespace

import httpx
import pytest
from test_cloudflare_api_retries import cloud
from test_cloudflare_catalog import MemoryCloud
from test_cloudflare_catalog import catalog as build_fixture
from test_cloudflare_handoff import invoke

from scripts import cloudflare_catalog as catalog
from scripts import cloudflare_checkpoint as checkpoint
from scripts import cloudflare_http as helpers


@pytest.fixture(autouse=True)
def isolate_runner(monkeypatch):
    monkeypatch.delenv("RUNNER_TEMP", raising=False)


def ok(*metadata):
    return httpx.Response(200, json={"success": True, "result": [
        {"success": True, "results": [i], "meta": meta}
        for i, meta in enumerate(metadata or ({},))
    ]})


def overload():
    return httpx.Response(429, json={"errors": [{"code": 7429}]})


def publisher(monkeypatch, responses):
    obj = cloud(monkeypatch, responses)
    obj.database = "offline"
    metrics = Counter()

    def add(name, value=1):
        metrics[name] += value

    obj._transfers = SimpleNamespace(metrics=metrics, add=add)
    return obj


def test_bulk_pressure_spans_batches_and_recovers(monkeypatch):
    obj = publisher(monkeypatch, [ok(), overload(), ok(), ok(), ok(), ok(), ok()])
    monkeypatch.setattr(catalog, "D1_WRITE_BATCH_SIZE", 1)
    pauses = []

    now = 100.0
    monkeypatch.setattr(catalog.time, "monotonic", lambda: now)

    def sleep(delay):
        nonlocal now
        pauses.append(delay)
        now += delay

    monkeypatch.setattr(catalog.time, "sleep", sleep)
    obj.insert_rows([[1], [2]])
    obj.insert_rows([["a" * 513000]], repair=True)
    obj.expire_rows(2, [[1], [2], [3]])
    assert pauses == pytest.approx([.25, 11, 1, .5, .25, .25])
    assert obj.transfers().metrics["d1_overloads"] == 1
    assert obj.transfers().metrics["d1_write_wait_seconds"] == pytest.approx(2.25)


def test_failed_batch_still_paces_next_call(monkeypatch):
    obj = publisher(monkeypatch, [httpx.Response(400), ok()])
    pauses = []
    monkeypatch.setattr(catalog.time, "monotonic", lambda: 10)
    monkeypatch.setattr(catalog.time, "sleep", pauses.append)
    with pytest.raises(RuntimeError, match="400"):
        obj.insert_rows([[1]])
    obj.expire_rows(2, [[1]])
    assert pauses == [.25]


@pytest.mark.parametrize("sql", [
    "UPDATE counters SET n=n+1", "DELETE FROM t WHERE rowid IN (SELECT min(rowid) FROM t)",
    "INSERT INTO t VALUES(1) ON CONFLICT DO UPDATE SET n=n+1", "SELECT 1; UPDATE t SET n=n+1",
])
@pytest.mark.parametrize("failure", [httpx.ReadTimeout("lost"), httpx.Response(503), overload()])
def test_arbitrary_mutations_are_not_replayed(monkeypatch, sql, failure):
    obj = publisher(monkeypatch, [failure, ok()])
    with pytest.raises(RuntimeError, match="uncertain"):
        obj.sql(sql)
    assert obj.http.calls == 1


def test_bulk_retries_known_idempotent_writes(monkeypatch):
    obj = publisher(monkeypatch, [httpx.ReadTimeout("lost"), ok(), httpx.Response(503), ok()])
    obj.insert_rows([[1]], repair=True)
    obj.expire_rows(2, [[1]])
    assert obj.http.calls == 4


def test_server_metrics_include_all_results_and_ignore_bad_fields(monkeypatch, capsys):
    obj = publisher(monkeypatch, [ok(
        {"rows_read": 2, "rows_written": 3, "duration": .5, "timings": {"sql_duration_ms": .2}},
        {"rows_read": 4, "rows_written": 0, "duration": 2, "private": "secret"},
        {"rows_read": True, "duration": -1, "timings": [], "rows_written": "secret"}, None,
    )])
    with obj.phase("test"):
        assert obj.sql("SELECT 1") == [0]
    text = capsys.readouterr().out
    assert "secret" not in text
    metrics = json.loads(text.splitlines()[-1])["cloudflare_phase"]["metrics"]
    assert metrics["d1_rows_read"] == 6 and metrics["d1_rows_written"] == 3
    assert metrics["d1_duration_ms"] == 2.5 and metrics["d1_sql_duration_ms"] == .2


def test_overload_probes_once_without_auth(monkeypatch, capsys):
    calls = []

    @contextmanager
    def stream(method, url, **kwargs):
        calls.append((method, url, kwargs))
        yield httpx.Response(200, json={
            "components": [{"name": "D1", "status": "degraded_performance"}],
            "status": {"indicator": "minor", "description": "private"},
            "incidents": [{"name": "private", "components": [{"name": "D1"}]}],
        })

    monkeypatch.setattr(httpx, "stream", stream)
    obj = publisher(monkeypatch, [overload(), overload(), ok()])
    obj.status_probe = helpers.public_status
    assert obj.sql("SELECT ?", ["private"]) == [0]
    assert len(calls) == 1 and obj.http.calls == 3
    method, url, kwargs = calls[0]
    assert method == "GET" and url == "https://www.cloudflarestatus.com/api/v2/summary.json"
    assert kwargs == {"timeout": 2, "trust_env": False, "follow_redirects": False}
    output = capsys.readouterr().out
    assert "degraded_performance" in output and '"d1_incidents": 1' in output
    assert "private" not in output


def test_status_errors_do_not_mask_overload_or_recovery(monkeypatch, capsys):
    obj = publisher(monkeypatch, [overload(), ok()])

    def failed():
        raise httpx.ReadTimeout("private error")

    obj.status_probe = failed
    assert obj.sql("SELECT 1") == [0]
    output = capsys.readouterr().out
    assert "unavailable" in output and "private" not in output


def test_overload_jitter_has_spread_at_cap_and_above_hint(monkeypatch):
    response = httpx.Response(429, headers={"Retry-After": "30"}, json={"errors": [{"code": 7429}]})
    obj = publisher(monkeypatch, [response] * 4 + [ok()])
    pauses = []
    monkeypatch.setattr(catalog.random, "uniform", lambda low, high: high)
    monkeypatch.setattr(catalog.time, "sleep", pauses.append)
    obj.sql("SELECT 1")
    assert all(30 < delay <= 60 for delay in pauses)
    assert pauses[-1] == 60


def test_backpressure_caps_and_decays_only_on_clean_batches(monkeypatch):
    obj = publisher(monkeypatch, [overload()] * 5 + [ok(), ok(), ok()])
    delays = []
    monkeypatch.setattr(catalog.time, "monotonic", lambda: 100)
    monkeypatch.setattr(catalog.time, "sleep", delays.append)
    obj.insert_rows([[1]])
    obj.expire_rows(2, [[1]])
    obj.insert_rows([[2]])
    assert delays == [11, 22, 44, 45, 45, 4, 2]


def test_status_wall_timeout_does_not_wait_for_stalled_probe(monkeypatch):
    waits = []

    class StalledThread:
        def __init__(self, *, target, daemon):
            assert daemon

        def start(self):
            pass

        def join(self, timeout):
            waits.append(timeout)

    monkeypatch.setattr(helpers, "Thread", StalledThread)
    assert helpers.diagnose_overload(lambda: {}) == {"status": "unavailable"}
    assert waits == [3]

def timed(monkeypatch, responses, durations):
    obj = publisher(monkeypatch, responses)
    monkeypatch.setattr(catalog, "D1_WRITE_BATCH_SIZE", 1)
    now = [100.0]
    waits = []
    elapsed = iter(durations)
    send = obj.http.request

    def request(*args, **kwargs):
        now[0] += next(elapsed)
        return send(*args, **kwargs)

    def sleep(delay):
        waits.append(delay)
        now[0] += delay

    monkeypatch.setattr(obj.http, "request", request)
    monkeypatch.setattr(catalog.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(catalog.time, "sleep", sleep)
    return obj, waits, now


def test_recurring_overload_slows_cleanup_and_inserts_then_expires(monkeypatch):
    responses = [overload(), ok(), ok(), ok()] * 2 + [ok(), ok(), ok()]
    obj, waits, now = timed(monkeypatch, responses, [0] * len(responses))
    for _ in range(3):
        obj.cleanup_query("SELECT 1", [])
    obj.insert_rows([[1], [2], [3]])
    obj.cleanup_query("SELECT 1", [])
    assert waits[-3:] == [2, 2, 2]
    now[0] += 61
    assert obj.pressure().retry_floor == .25
    obj.insert_rows([[4], [5]])
    assert waits[-1] == .25
    assert obj.http.calls == len(responses)


def verification_reads(duration=0):
    def response(row):
        return httpx.Response(200, json={"success": True, "result": [
            {"success": True, "results": [row], "meta": {"duration": duration}},
        ]})

    return [
        response({"kind": "item", "record_key": "k", "content_hash": catalog.record_hash({}),
                  "rid": 1, "bytes": 2}),
        response({"rid": 1, "data": "{}"}),
    ]


@pytest.mark.parametrize("server", [False, True])
def test_verification_reads_slow_then_recover_without_baseline_wait(monkeypatch, server):
    responses = verification_reads(400 if server else 0) * 2 + verification_reads() * 2
    obj, waits, _ = timed(monkeypatch, responses, [0 if server else 2] * 4 + [0] * 4)
    monkeypatch.setattr(obj, "iter_records", iter)
    for _ in range(4):
        obj.verify_database(1, [{"kind": "item", "key": "k", "data": {}}])
    assert obj.http.calls == 8
    assert waits == [.5, .5, .5]
    assert obj.pressure().retry_floor == .25


def test_healthy_verification_does_not_delay_first_write(monkeypatch):
    obj, waits, _ = timed(monkeypatch, [*verification_reads(), ok()], [0] * 3)
    monkeypatch.setattr(obj, "iter_records", iter)
    obj.verify_database(1, [{"kind": "item", "key": "k", "data": {}}])
    obj.insert_rows([[1]])
    assert obj.http.calls == 3
    assert not waits


def test_verification_reads_inherit_pressure(monkeypatch, checkpoint_storage):
    obj, waits, now = timed(monkeypatch, verification_reads() * 2, [0] * 4)
    prior = catalog.WritePressure("offline")
    prior.overloaded()
    prior.save_pacing()
    now[0] += .25
    monkeypatch.setattr(obj, "iter_records", iter)
    for _ in range(2):
        obj.verify_database(1, [{"kind": "item", "key": "k", "data": {}}])
    assert obj.http.calls == 4
    assert waits == [.75, .5]
    assert catalog.WritePressure("offline").retry_floor == .25


def test_ordinary_select_does_not_pace_or_adjust_pressure(monkeypatch):
    obj, waits, now = timed(monkeypatch, [ok()] * 5, [2, 2, 2, 0, 0])
    obj.pressure().interval = .5
    obj.pressure().last_finish = now[0]
    for _ in range(3):
        obj.sql("SELECT 1")
    assert obj.pressure().retry_floor == .5
    for _ in range(2):
        obj.sql("SELECT 1")
    assert obj.pressure().retry_floor == .5
    assert not waits


def test_healthy_and_isolated_spikes_keep_baseline(monkeypatch):
    obj, waits, _ = timed(monkeypatch, [ok()] * 7, [.1, 2, .1, 2, 2, .1, .1])
    obj.insert_rows([[i] for i in range(7)])
    assert waits == pytest.approx([.25] * 6)


@pytest.mark.parametrize("server", [False, True])
def test_sustained_latency_slows_then_recovers(monkeypatch, server):
    slow = ok({"duration": 400}) if server else ok()
    obj, waits, _ = timed(monkeypatch, [slow] * 6 + [ok()] * 5,
                          ([.5] if server else [1.5]) * 6 + [.1] * 5)
    obj.insert_rows([[i] for i in range(6)])
    obj.expire_rows(1, [[i] for i in range(5)])
    assert waits == pytest.approx([.25, .25, .5, .5, .5, 1, 1, .5, .5, .25])
    assert obj.transfers().metrics["d1_throttle_increases"] == 2


def test_latency_includes_retries_not_pacing_and_counts_ambiguous_failure(monkeypatch):
    obj, waits, _ = timed(monkeypatch, [ok(), overload(), ok(), httpx.ReadTimeout("lost")],
                          [.1, .2, .3, .4])
    obj.insert_rows([[1], [2]])
    with pytest.raises(RuntimeError, match="uncertain"):
        obj.sql("UPDATE t SET n=n+1")
    assert waits == pytest.approx([.25, 11])
    assert obj.http.calls == 4
    metrics = obj.transfers().metrics
    assert metrics["d1_latency_ms_samples"] == 3
    assert metrics["d1_latency_ms"] == pytest.approx(12000)
    assert metrics["d1_attempt_ms"] == pytest.approx(1000)
    assert metrics["d1_attempt_ms_samples"] == 4
    assert metrics["d1_retry_wait_seconds"] == 11


def test_repeated_congestion_opens_then_allows_one_probe(monkeypatch):
    obj, waits, now = timed(monkeypatch, [overload(), ok()] * 4, [.1] * 8)
    for _ in range(3):
        obj.sql("SELECT 1")
    # All three operations succeeded. Pause before the next one rather than
    # forcing a full workflow rerun. A failed half-open probe is terminal.
    with pytest.raises(RuntimeError, match="7429"):
        obj.sql("SELECT 1")
    assert waits == pytest.approx([11, 11, 11, 60])
    assert obj.http.calls == 7
    with pytest.raises(RuntimeError, match="circuit"):
        obj.sql("SELECT 1")
    now[0] += 60
    assert obj.sql("SELECT 1") == [0]
    assert obj.http.calls == 8


def test_optional_retention_defers_but_source_purge_still_runs(monkeypatch):
    obj, _, _ = timed(monkeypatch, [ok()] * 7, [2] * 3 + [.1] * 4)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    calls = []
    obj.finish_source_purge = lambda doc: calls.append("purge")
    obj.prune = lambda *args, **kwargs: calls.append("prune")
    document = {"manifest": {"generation": "offline"}}
    obj.insert_rows([[1], [2], [3]])
    obj.finish_publication(document)
    assert calls == ["purge"]
    outcome = obj.publication_metrics["publication_outcome"]
    assert outcome["published"] and outcome["retention"] == "deferred"
    obj.insert_rows([[4], [5], [6], [7]])
    obj.finish_publication(document)
    assert calls == ["purge", "purge", "prune"]


def test_activation_does_not_clear_bulk_overload(monkeypatch):
    obj, waits, _ = timed(monkeypatch, [overload()] * 2 + [ok()] * 4, [.1] * 6)
    obj.insert_rows([[1]])
    obj.sql("SELECT COUNT(*) FROM catalog_records")
    obj.replayable_write("UPDATE catalog_state SET active_seq=? WHERE id=1", [2])
    assert obj.pressure().defer_retention
    obj.cleanup_query("SELECT 1", [])
    assert waits == pytest.approx([11, 22, 1.8])


def test_exhaustion_stops_cleanup_and_unsafe_writes_without_waiting(monkeypatch):
    obj, waits, _ = timed(monkeypatch, [httpx.Response(503)] * 5 + [ok()], [.1] * 6)
    with pytest.raises(RuntimeError, match="exhausted"):
        obj.insert_rows([[1]])
    with pytest.raises(RuntimeError, match="circuit"):
        obj.cleanup_query("SELECT 1", [])
    with pytest.raises(RuntimeError, match="circuit"):
        obj.sql("UPDATE t SET n=n+1")
    assert obj.http.calls == 5
    assert waits == [1, 2, 4, 8]
    metrics = obj.transfers().metrics
    assert metrics["d1_circuit_opens"] == 1
    assert metrics["d1_circuit_rejections"] == 2


@pytest.mark.parametrize("failure,delay", [
    (httpx.ReadTimeout("lost"), 4),
    (httpx.Response(503), 4),
    (httpx.Response(429, headers={"Retry-After": "7"}), 7),
])
def test_slow_batch_floor_applies_to_retries(monkeypatch, failure, delay):
    obj, waits, _ = timed(monkeypatch, [ok()] * 12 + [failure, ok()], [2] * 12 + [.1, .1])
    obj.insert_rows([[i] for i in range(12)])
    assert obj.pressure().interval == 4
    waits.clear()
    obj.expire_rows(2, [[1]])
    assert waits == pytest.approx([4, delay])
    assert obj.transfers().metrics["d1_retry_wait_seconds"] == delay


@pytest.fixture
def checkpoint_storage(monkeypatch, tmp_path):
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path / "runner"))
    monkeypatch.setenv("GITHUB_RUN_ID", "123")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    monkeypatch.setenv("GITHUB_JOB", "refresh")
    monkeypatch.setattr(catalog, "ROOT", tmp_path)
    storage = MemoryCloud(tmp_path)
    cache = tmp_path / "internal/cache"
    cache.mkdir(parents=True)
    (cache / "progress.json").write_text('{"done":1}')
    return storage


def checkpoint_client(monkeypatch, storage, responses):
    client = publisher(monkeypatch, responses)
    client.get, client.put, client.s3 = storage.get, storage.put, storage.s3
    client.bucket = storage.bucket
    del client._transfers
    return client


@pytest.mark.parametrize("outcome", ["recovered", "failed", "long-hint"])
def test_phase_final_checkpoint_after_intermediate_exhaustion(
    monkeypatch, tmp_path, checkpoint_storage, outcome
):
    from scripts import run_catalog_refresh as refresh
    from scripts.cloudflare_pressure import D1CooldownPending

    failures = [httpx.Response(503)] * 5
    if outcome == "long-hint":
        failures[-1] = httpx.Response(503, headers={"Retry-After": "180"})
    probe = httpx.Response(503) if outcome == "failed" else ok()
    client = checkpoint_client(monkeypatch, checkpoint_storage, [ok(), *failures, probe, ok()])
    runner = refresh.Refresh(tmp_path, cloudflare=True)
    runner._cloud = client
    now = [1000]
    waits = []

    def sleep(delay):
        waits.append(delay)
        now[0] += delay

    class Child:
        returncode = None
        running = True

        def poll(self):
            if self.running:
                now[0] += runner.interval
                self.running = False
            elif self.returncode is None:
                now[0] += 13
                self.returncode = 0
            return self.returncode

    monkeypatch.setattr(refresh.subprocess, "Popen", lambda *a, **kw: Child())
    monkeypatch.setattr(catalog.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(catalog.time, "sleep", sleep)
    if outcome == "recovered":
        runner.phase("BUNDLES", ["fixed-command"])
        assert not client.pressure().circuit_path.exists()
    else:
        error = D1CooldownPending if outcome == "long-hint" else RuntimeError
        with pytest.raises(error, match="budget" if outcome == "long-hint" else "exhausted"):
            runner.phase("BUNDLES", ["fixed-command"])
        remaining = 167 if outcome == "long-hint" else 60
        assert float(client.pressure().circuit_path.read_bytes()) == now[0] + remaining
        with pytest.raises(RuntimeError, match="circuit"):
            runner.checkpoint(force=True)
    assert waits == [2, 1, 2, 4, 8] + ([] if outcome == "long-hint" else [47])
    assert client.http.calls == (6 if outcome == "long-hint" else 7)
    if outcome == "recovered":
        jobs = tmp_path / "internal/cache/refresh-jobs.json"
        jobs.unlink()
        client.restore_checkpoint()
        assert json.loads(jobs.read_bytes())[0]["status"] == "COMPLETED"


@pytest.mark.parametrize("signal, floor", [("retry", 1), ("slow", .5), ("clean", .25)])
def test_resumed_cleanup_pressure_reaches_publication_and_retention(
    monkeypatch, tmp_path, checkpoint_storage, signal, floor
):
    storage = checkpoint_storage
    build_fixture(tmp_path)
    handoff = tmp_path / "handoff"
    (tmp_path / "internal/cache/source-removals.json").write_text('["https://github.com/x/y"]')
    storage.publish(handoff=handoff)
    responses = [overload(), ok()] if signal == "retry" else [ok()] * 3
    client, waits, _ = timed(monkeypatch, responses, [2 if signal == "slow" else 0] * 3)
    storage._pressure = client.pressure()

    def cleanup(sequence):
        for _ in range(1 if signal == "retry" else 3):
            client.cleanup_query("SELECT 1", [])

    monkeypatch.setattr(storage, "purge_record_versions", cleanup)
    invoke(monkeypatch, storage, "resume-purge")
    assert not storage.document(storage.active())["source_purge_pending"]
    assert client.pressure().retry_floor == floor
    if signal == "retry":
        assert waits == [11]
    storage._pressure = catalog.WritePressure("offline")
    invoke(monkeypatch, storage, "publish", "--handoff", handoff)
    assert json.loads(handoff.read_bytes())["interval"] == floor
    storage._pressure = catalog.WritePressure("offline")
    invoke(monkeypatch, storage, "maintain", "--handoff", handoff)
    outcome = storage.publication_metrics["publication_outcome"]
    assert outcome["retention"] == ("completed" if signal == "clean" else "deferred")


def test_optional_prune_cooldown_defers_only_final_checkpoint(
    monkeypatch, tmp_path, checkpoint_storage, capsys
):
    storage = checkpoint_storage
    build_fixture(tmp_path)
    handoff = tmp_path / "handoff"
    storage.publish(handoff=handoff)
    failure = httpx.Response(429, headers={"Retry-After": "180"})
    client, _, now = timed(monkeypatch, [failure], [0])
    storage._pressure = client.pressure()
    monkeypatch.setattr(storage, "prune", lambda *a, **kw: client.cleanup_query("SELECT 1", []))
    with monkeypatch.context() as step:
        invoke(step, storage, "maintain", "--handoff", handoff)
    assert storage.publication_metrics["publication_outcome"]["retention"] == "failed"
    deadline = now[0] + 180
    before = storage.objects.copy()
    strict = checkpoint_client(monkeypatch, storage, [])
    with monkeypatch.context() as step, pytest.raises(RuntimeError, match="circuit"):
        step.delenv("CATALOG_PURGE_COMPLETE", raising=False)
        invoke(step, strict, "checkpoint")
    assert not strict.http.calls and storage.objects == before
    monkeypatch.setenv("CATALOG_PURGE_COMPLETE", "true")
    fresh = checkpoint_client(monkeypatch, storage, [])
    with monkeypatch.context() as step:
        invoke(step, fresh, "checkpoint")
    assert "::warning::Checkpoint deferred" in capsys.readouterr().out
    assert not fresh.http.calls and storage.objects == before
    assert fresh.pressure().open_until == deadline
    now[0] = deadline
    failed = checkpoint_client(monkeypatch, storage, [httpx.Response(503)])
    with monkeypatch.context() as step, pytest.raises(RuntimeError, match="exhausted"):
        invoke(step, failed, "checkpoint")
    assert failed.http.calls == 1 and storage.objects == before
    now[0] += 60
    active = storage.active()
    state = httpx.Response(200, json={"success": True, "result": [
        {"success": True, "results": [active]},
    ]})
    recovered = checkpoint_client(monkeypatch, storage, [state, state])
    invoke(monkeypatch, recovered, "checkpoint")
    manifest = json.loads(storage.objects[checkpoint.MANIFEST_KEY])
    assert manifest["catalog_generations"] == [active["generation"]] * 2
    assert "internal/cache/progress.json" in manifest["files"]
    assert not recovered.pressure().circuit_path.exists()


def interrupted_retry(stage, seconds):
    failure = httpx.Response(503) if stage in {"http", "terminal", "first-http"} else overload()
    if seconds is not None:
        failure.headers["Retry-After"] = str(seconds)
    if stage in {"transport", "first-transport"}:
        failure = httpx.ReadTimeout("lost")
    with pytest.MonkeyPatch.context() as patch:
        prior = {
            "later": 1, "exhausted": catalog.D1_OVERLOAD_ATTEMPTS - 1,
            "http": 3, "transport": 3, "terminal": 4,
            "second-write": 1, "third-write": 2,
        }.get(stage, 0)
        client, _, now = timed(patch, [overload()] * prior + [failure], [0] * (prior + 1))
        if stage in {"between-writes", "second-write", "third-write"}:
            from scripts import cloudflare_pressure as pressure

            save = pressure.atomic_write

            def stop_after_commit(path, data):
                save(path, data)
                if client.http.calls > prior:
                    os._exit(43)

            patch.setattr(pressure, "atomic_write", stop_after_commit)
        if stage == "probe":
            client.pressure().open_until = now[0]
        if stage == "later":
            patch.setattr(catalog.random, "uniform", lambda low, high: high)

        # Bypass the query context manager's finally block, as a killed runner would.
        def sleep(delay):
            if client.http.calls > prior:
                os._exit(42)
            now[0] += delay
            if stage == "exhausted" and client.http.calls == prior:
                client.status_probe = lambda: os._exit(42)
            if stage == "terminal" and client.http.calls == prior:
                patch.setattr(catalog, "error_details", lambda response: os._exit(42))
            if stage in {"http", "transport"} and client.http.calls == prior:
                patch.setattr(catalog.random, "uniform", lambda low, high: .5)

        patch.setattr(catalog.time, "sleep", sleep)
        if stage in {"diagnostic", "probe", "unsafe"}:
            client.status_probe = lambda: os._exit(42)
        client.sql("UPDATE t SET n=n+1" if stage == "unsafe" else "SELECT 1")


def kill_during_retry(stage, seconds):
    child = multiprocessing.get_context("spawn").Process(
        target=interrupted_retry, args=(stage, seconds)
    )
    child.start()
    child.join(15)
    if child.is_alive():
        child.kill()
        child.join()
    interrupted_commit = stage in {"between-writes", "second-write", "third-write"}
    assert child.exitcode == (43 if interrupted_commit else 42)


@pytest.mark.parametrize("record", [
    {"deadline": True, "overload_interval": 4},
    {"deadline": 150, "overload_interval": True},
    {"deadline": 150, "overload_interval": 3},
    {"deadline": 150},
])
def test_invalid_cooldown_preserves_pacing_and_handoff(
    monkeypatch, checkpoint_storage, capsys, record
):
    prior = catalog.WritePressure("offline")
    prior.overload_interval = 2
    prior.save_pacing()
    assert prior.circuit_path is not None
    prior.circuit_path.write_text(json.dumps(record))
    client, waits, _ = timed(monkeypatch, [ok()], [0])
    state = client.pressure()
    state.open_until = 120
    state.pause_pending = True
    assert client.sql("SELECT 1") == [0]
    assert waits == [20] and state.overload_interval == 2
    assert "::warning::Could not restore D1 cooldown" in capsys.readouterr().out


@pytest.mark.parametrize("stage,hint,received,delay,floor", [
    ("between-writes", None, 100, 11, 1),
    ("second-write", None, 111, 22, 2),
    ("third-write", 180, 133, 180, 4),
])
def test_checkpoint_after_first_retry_commit(
    monkeypatch, tmp_path, checkpoint_storage, stage, hint, received, delay, floor
):
    build_fixture(tmp_path)
    checkpoint_storage.publish(handoff=tmp_path / "handoff")
    active = checkpoint_storage.active()
    state = httpx.Response(200, json={"success": True, "result": [
        {"success": True, "results": [active]},
    ]})
    kill_during_retry(stage, hint)
    fresh = checkpoint_client(monkeypatch, checkpoint_storage, [state, httpx.Response(503), state])
    now = [received + 5]
    waits = []

    def sleep(seconds):
        waits.append((fresh.http.calls, seconds))
        now[0] += seconds

    monkeypatch.setattr(catalog.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(catalog.time, "sleep", sleep)
    if delay > 60:
        with pytest.raises(catalog.D1CooldownPending):
            fresh.checkpoint()
        assert not waits and fresh.http.calls == 0
        now[0] = received + delay - 30
    remaining = received + delay - now[0]
    fresh.checkpoint()
    assert waits == [(0, remaining), (2, floor)]
    assert fresh.http.calls == 3 and not fresh.pressure().circuit_path.exists()
    assert fresh.pressure().overload_interval == floor
    manifest = json.loads(checkpoint_storage.objects[checkpoint.MANIFEST_KEY])
    assert manifest["catalog_generations"] == [active["generation"]] * 2

    sibling, _, clock = timed(monkeypatch, [ok()], [0])
    clock[0] = now[0]
    assert sibling.pressure().overload_interval == floor
    sibling.insert_rows([[1]])
    assert catalog.WritePressure("offline").overload_interval == floor / 2


@pytest.mark.parametrize("stage", ["first-http", "first-transport", "diagnostic", "between-writes"])
def test_interrupted_retry_breaks_saved_streak(monkeypatch, checkpoint_storage, stage):
    prior = catalog.WritePressure("offline")
    # A clean sample halves overload pressure, so use a slow streak at the cap.
    capped = stage in {"diagnostic", "between-writes"}
    prior.interval = 1 if capped else 4
    prior.overload_interval = 4 if capped else .25
    prior.slow, prior.clean = (2, 0) if capped else (0, 1)
    prior.last_finish = 95
    prior.save_pacing()
    kill_during_retry(stage, None)

    client, waits, _ = timed(monkeypatch, [ok()] * 3, [int(capped)] * 3)
    state = client.pressure()
    if stage != "between-writes":
        assert state.inherited_pacing and state.slow == state.clean == 0
    client.insert_rows([[1]])
    assert waits == [11 if capped else 4]
    assert state.interval == prior.interval
    assert (state.slow, state.clean) == ((1, 0) if capped else (0, 1))
    client.insert_rows([[2], [3]] if capped else [[2]])
    assert state.interval == 2


@pytest.mark.parametrize("stage,seconds,elapsed,cooldown", [
    ("sleep", 30, 0, 30), ("diagnostic", 30, 0, 30), ("diagnostic", 180, 0, 180),
    ("sleep", None, 0, 11), ("diagnostic", 2, 0, 11), ("later", 2, 16.5, 33),
    ("exhausted", None, 11 + 22 + 44 + 5 * 45, 60), ("probe", 2, 0, 60),
    ("unsafe", None, 0, 60),
    ("http", None, 11 + 22 + 44, 8.5), ("http", 1, 11 + 22 + 44, 8.5),
    ("transport", None, 11 + 22 + 44, 8.5), ("terminal", 1, 11 + 22 + 44 + 45, 60),
])
def test_checkpoint_after_interrupted_retry(
    monkeypatch, checkpoint_storage, stage, seconds, elapsed, cooldown
):
    kill_during_retry(stage, seconds)
    fresh = checkpoint_client(monkeypatch, checkpoint_storage, [httpx.Response(503), ok()])
    expected = {"later": 2, "exhausted": 4, "http": 4, "transport": 4, "terminal": 4}
    assert fresh.pressure().overload_interval == expected.get(stage, 1)
    now = [105.0 + elapsed]
    waits = []

    def sleep(delay):
        assert fresh.http.calls == 0
        waits.append(delay)
        now[0] += delay

    monkeypatch.setattr(catalog.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(catalog.time, "sleep", sleep)
    remaining = cooldown - 5
    if cooldown > 60:
        with pytest.raises(catalog.D1CooldownPending):
            fresh.checkpoint()
        assert not waits and fresh.http.calls == 0
        remaining = 25
        now[0] = 100 + elapsed + cooldown - remaining
    with pytest.raises(RuntimeError, match="exhausted"):
        fresh.checkpoint()
    assert waits == [remaining] and fresh.http.calls == 1


def test_diagnostics_consume_overload_wait(monkeypatch, checkpoint_storage):
    client, waits, now = timed(monkeypatch, [overload(), ok()], [0, 0])

    def probe():
        now[0] += 2
        return {}

    client.status_probe = probe
    assert client.sql("SELECT 1") == [0]
    assert waits == [9]
    assert not client.pressure().circuit_path.exists()


def test_successful_retry_clears_provider_deadline(monkeypatch, checkpoint_storage):
    failure = httpx.Response(429, headers={"Retry-After": "30"})
    client, waits, _ = timed(monkeypatch, [failure, ok(), httpx.Response(503), ok()], [0] * 4)
    assert client.sql("SELECT 1") == [0]
    assert not client.pressure().circuit_path.exists()
    assert client.sql("SELECT 1") == [0]
    assert waits == [30, 1]
    assert not client.pressure().circuit_path.exists()


def test_mixed_retries_keep_attempt_budget_and_clear_deadline(monkeypatch, checkpoint_storage):
    responses = [httpx.ReadTimeout("lost"), httpx.Response(503)] * 2 + [ok()]
    client, waits, _ = timed(monkeypatch, responses, [0] * 5)
    client.pressure().interval = 4
    assert client.sql("SELECT 1") == [0]
    assert waits == [4, 4, 4, 8] and client.http.calls == 5
    assert not client.pressure().circuit_path.exists()
    assert client.pressure().open_until is None


@pytest.mark.parametrize("failure", [httpx.Response(429), overload(), httpx.Response(503)])
def test_overflowing_retry_after_blocks_fresh_publisher(monkeypatch, checkpoint_storage, failure):
    failure.headers["Retry-After"] = "9" * 400
    client, waits, now = timed(monkeypatch, [failure, ok()], [0, 0])
    with pytest.raises(RuntimeError, match="cooldown longer"):
        client.sql("SELECT 1")
    assert client.http.calls == 1 and not waits

    fresh, waits, clock = timed(monkeypatch, [ok()], [0])
    clock[0] = now[0] + 86400
    with pytest.raises(catalog.D1CooldownPending):
        fresh.sql("SELECT 1")
    assert fresh.http.calls == 0 and not waits
    assert fresh.pressure().open_until == client.pressure().open_until == sys.float_info.max


@pytest.mark.parametrize("stage", ["initial", "exhausted", "probe", "unsafe"])
def test_long_retry_after_survives_fresh_checkpoint(monkeypatch, checkpoint_storage, stage):
    failures = [httpx.Response(503)] * (4 if stage == "exhausted" else 0)
    failures.append(httpx.Response(429, headers={"Retry-After": "180"}))
    obj, waits, now = timed(monkeypatch, failures, [0] * len(failures))
    if stage == "probe":
        obj.pressure().open_until = now[0]
    error = "uncertain" if stage == "unsafe" else "cooldown|exhausted"
    with pytest.raises(RuntimeError, match=error):
        obj.sql("UPDATE t SET n=n+1" if stage == "unsafe" else "SELECT 1")
    assert waits == ([1, 2, 4, 8] if stage == "exhausted" else [])
    deadline = now[0] + 180
    now[0] += 61
    fresh = checkpoint_client(monkeypatch, checkpoint_storage, [ok()])
    waits.clear()

    def sleep(delay):
        waits.append(delay)
        now[0] += delay

    monkeypatch.setattr(catalog.time, "sleep", sleep)
    with pytest.raises(RuntimeError, match="circuit"):
        fresh.checkpoint()
    assert fresh.http.calls == 0 and not waits
    assert fresh.pressure().open_until == obj.pressure().open_until == deadline
    now[0] = deadline - 30
    fresh.checkpoint()
    assert checkpoint.MANIFEST_KEY in checkpoint_storage.objects
    assert waits == [30] and fresh.http.calls == 1
    assert not fresh.pressure().circuit_path.exists()


def interrupted_publisher():
    with pytest.MonkeyPatch.context() as patch:
        client, _, _ = timed(patch, [ok()] * 12, [2] * 12)
        client.insert_rows([[i] for i in range(12)])
        assert client.pressure().retry_floor == 4
        os._exit(42)


def test_checkpoint_after_interrupted_publisher(monkeypatch, checkpoint_storage):
    child = multiprocessing.get_context("spawn").Process(target=interrupted_publisher)
    child.start()
    child.join(15)
    if child.is_alive():
        child.kill()
        child.join()
    assert child.exitcode == 42

    fresh = checkpoint_client(monkeypatch, checkpoint_storage, [httpx.Response(503), ok()])
    waits = []
    monkeypatch.setattr(catalog.time, "sleep", waits.append)
    fresh.checkpoint()
    assert waits == [4] and fresh.http.calls == 2
    assert checkpoint.MANIFEST_KEY in checkpoint_storage.objects


@pytest.mark.parametrize("fault", ["cooldown", "pacing"])
def test_runner_fault_preserves_activation(
    monkeypatch, tmp_path, checkpoint_storage, capsys, fault
):
    from scripts import cloudflare_pressure as pressure

    storage = checkpoint_storage
    build_fixture(tmp_path)
    handoff = tmp_path / "handoff"
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "outputs"))
    sql = storage.sql
    failures = []

    def responses(statement, params):
        yield httpx.Response(503)
        yield httpx.Response(200, json={"success": True, "result": [
            {"success": True, "results": sql(statement, params)}
        ]})

    def activate(statement, params=()):
        if statement.startswith("UPDATE catalog_state SET active_seq=?"):
            client.http.responses = responses(statement, params)
            return client.sql(statement, params)
        return sql(statement, params)

    client, waits, _ = timed(monkeypatch, [], [0, 0])
    storage._pressure = client.pressure()
    monkeypatch.setattr(storage, "sql", activate)
    target = storage.pressure().circuit_path.with_suffix("." + fault)
    owner, name = (pressure.Path, "unlink") if fault == "cooldown" else (pressure, "atomic_write")
    original = getattr(owner, name)

    def fail(path, *args, **kwargs):
        if path == target:
            failures.append(path)
            raise OSError("private-runner-path")
        return original(path, *args, **kwargs)

    with monkeypatch.context() as step:
        step.setattr(owner, name, fail)
        invoke(step, storage, "publish", "--handoff", handoff)
    assert failures and waits == [1] and client.http.calls == 2
    assert "activated=true" in (tmp_path / "outputs").read_text()
    receipt = json.loads(handoff.read_bytes())
    assert receipt["generation"] == storage.active()["generation"]
    assert receipt["published"] and receipt["open_until"] is None and receipt["congested"] == 1
    output = capsys.readouterr().out
    assert "::warning::" in output and "private-runner-path" not in output
    fresh, _, _ = timed(monkeypatch, [ok()], [0])
    assert fresh.sql("SELECT 1") == [0] and fresh.http.calls == 1
    assert not fresh.pressure().circuit_path.exists()
    storage._pressure = fresh.pressure()
    invoke(monkeypatch, storage, "maintain", "--handoff", handoff)
    assert storage.publication_metrics["publication_outcome"]["retention"] == "deferred"


@pytest.mark.parametrize("failed_save,expected", [(True, 4), (False, 2)])
def test_first_active_retry_uses_latest_pacing(
    monkeypatch, tmp_path, checkpoint_storage, failed_save, expected
):
    from scripts import cloudflare_pressure as pressure

    storage = checkpoint_storage
    build_fixture(tmp_path)
    handoff = tmp_path / "handoff"
    prior = catalog.WritePressure("offline")
    prior.interval, prior.clean = .5, 1
    prior.save_pacing()
    assert prior.circuit_path is not None
    path = prior.circuit_path.with_suffix(".pacing")
    original = path.read_bytes()
    save = pressure.atomic_write
    failures = []

    def replace(target, data):
        if failed_save and target == path:
            failures.append(target)
            raise OSError("pacing replacement failed")
        save(target, data)

    with monkeypatch.context() as step:
        client, _, _ = timed(step, [ok()] * 9, [2] * 9)
        storage._pressure = client.pressure()
        step.setattr(pressure, "atomic_write", replace)
        for _ in range(9):
            client.cleanup_query("SELECT 1", [])
        invoke(step, storage, "publish", "--handoff", handoff)
    assert json.loads(handoff.read_bytes())["interval"] == 4
    if failed_save:
        assert failures and path.read_bytes() == original
    else:
        recovered, _, _ = timed(monkeypatch, [ok(), ok()], [0, 0])
        for _ in range(2):
            recovered.cleanup_query("SELECT 1", [])
        assert catalog.WritePressure("offline").retry_floor == 2

    active = httpx.Response(200, json={"success": True, "result": [
        {"success": True, "results": [storage.active()]},
    ]})
    fresh, waits, _ = timed(monkeypatch, [httpx.Response(503), active], [0, 0])
    storage._pressure = fresh.pressure()
    monkeypatch.setattr(storage, "active", fresh.active)
    invoke(monkeypatch, storage, "maintain", "--handoff", handoff)
    assert waits == [expected] and fresh.http.calls == 2
    assert catalog.WritePressure("offline").retry_floor == expected
    assert storage.publication_metrics["publication_outcome"]["retention"] == "deferred"


def test_runner_fault_preserves_provider_failure(monkeypatch, checkpoint_storage, capsys):
    failures = []

    def fail(path, data):
        failures.append(path.suffix)
        raise OSError("private-runner-path")

    failure = httpx.Response(503, headers={"Retry-After": "180"})
    client, waits, now = timed(monkeypatch, [failure, ok()], [0, 0])
    with monkeypatch.context() as step:
        step.setattr("scripts.cloudflare_pressure.atomic_write", fail)
        with pytest.raises(RuntimeError, match="cooldown longer"):
            client.sql("SELECT 1")
        client.close()
    assert failures == [".cooldown", ".pacing", ".pacing"]
    assert client.pressure().open_until == now[0] + 180
    with pytest.raises(RuntimeError, match="circuit"):
        client.sql("SELECT 1")
    assert not waits and client.http.calls == 1
    output = capsys.readouterr().out
    assert "::warning::" in output and "private-runner-path" not in output
    now[0] += 180
    assert client.sql("SELECT 1") == [0] and client.pressure().open_until is None


@pytest.mark.parametrize("fault", ["unreadable", "malformed", "invalid-values"])
def test_runner_fault_keeps_handoff_deadline(monkeypatch, checkpoint_storage, capsys, fault):
    client, waits, now = timed(monkeypatch, [ok()], [0])
    path = catalog.WritePressure("offline").circuit_path
    assert path is not None
    path.parent.mkdir()
    pacing = path.with_suffix(".pacing")
    if fault == "unreadable":
        path.mkdir()
        pacing.mkdir()
    elif fault == "malformed":
        path.write_text("private-runner-path")
        pacing.write_text("private-runner-path")
    else:
        path.write_text("inf")
        pacing.write_text(json.dumps(dict(interval=4, overload_interval=1, defer=True,
                                          slow=0, clean=0, congested=1, last_finish="bad")))
    state = client.pressure()
    assert not state.inherited_pacing and state.retry_floor == .25
    state.open_until = now[0] + 20
    state.pause_pending = True
    assert client.sql("SELECT 1") == [0]
    assert waits == [20] and state.open_until is None
    output = capsys.readouterr().out
    assert output.count("::warning::") >= 2 and "private-runner-path" not in output


@pytest.mark.parametrize("slow,clean,congested,interval", [
    (3, 0, 0, 1), (99, 0, 0, 1), (0, 2, 0, 1), (0, 99, 0, 1),
    (1, 1, 0, 1), (1, 0, 1, 1), (0, 1, 1, 1), (0, 1, 0, .25),
    (-1, 0, 0, 1), (0, -1, 0, 1), (True, 0, 0, 1), (0, 1.0, 0, 1),
])
def test_reject_unreachable_pacing_streaks(
    checkpoint_storage, capsys, slow, clean, congested, interval
):
    prior = catalog.WritePressure("offline")
    prior.interval, prior.overload_interval, prior.last_finish = interval, 2, 10
    prior.slow, prior.clean, prior.congested = slow, clean, congested
    prior.save_pacing()

    state = catalog.WritePressure("offline")
    assert not state.inherited_pacing and not state.defer_retention
    assert (state.slow, state.clean, state.congested) == (0, 0, 0)
    assert state.retry_floor == .25 and state.last_finish is None
    assert "::warning::Could not restore D1 pacing" in capsys.readouterr().out


@pytest.mark.parametrize("slow,clean,elapsed,expected", [(2, 0, 1, 2), (0, 1, 0, .5)])
def test_restore_partial_pacing_streaks(
    monkeypatch, checkpoint_storage, slow, clean, elapsed, expected
):
    prior = catalog.WritePressure("offline")
    prior.interval = 1
    prior.slow, prior.clean = slow, clean
    prior.save_pacing()

    client, _, _ = timed(monkeypatch, [ok()], [elapsed])
    state = client.pressure()
    assert state.inherited_pacing and (state.slow, state.clean) == (slow, clean)
    client.insert_rows([[1]])
    assert state.interval == expected and state.slow == state.clean == 0


@pytest.mark.parametrize("batch", ["bulk", "verification", "cleanup"])
@pytest.mark.parametrize("interval,slow,clean,elapsed", [(4, 0, 1, 2), (1, 2, 0, 0)])
def test_interrupted_batch_replaces_saved_streak(
    monkeypatch, checkpoint_storage, batch, interval, slow, clean, elapsed
):
    prior = catalog.WritePressure("offline")
    prior.interval = interval
    prior.slow, prior.clean = slow, clean
    prior.save_pacing()

    client, _, _ = timed(monkeypatch, [ok()], [elapsed])
    assert (client.pressure().slow, client.pressure().clean) == (slow, clean)
    if batch == "bulk":
        client.insert_rows([[1]])
    elif batch == "verification":
        client.sql(catalog.VerificationRead("SELECT 1"))
    else:
        client.cleanup_query("SELECT 1", [])

    # Lose the publisher before close. The old streak must not complete.
    fresh, _, _ = timed(monkeypatch, [ok()], [0 if elapsed else 2])
    state = fresh.pressure()
    restored = state.slow, state.clean
    fresh.insert_rows([[2]])
    assert state.interval == interval
    assert restored == ((1, 0) if elapsed else (0, 1))


def test_pacing_writes_only_on_pressure_changes(monkeypatch, checkpoint_storage):
    from scripts import cloudflare_pressure as pressure

    writes = []
    save = pressure._persist

    def record(path, data=None):
        writes.append(json.loads(data)["interval"] if data else None)
        save(path, data)

    monkeypatch.setattr(pressure, "_persist", record)
    durations = [0] * 5 + [2] * 15 + [0] * 13
    client, _, _ = timed(monkeypatch, [ok()] * len(durations), durations)
    client.insert_rows([[i] for i in range(5)])
    assert not writes
    client.insert_rows([[i] for i in range(5, len(durations))])
    # Each partial streak changes the next decision. Recovery clears the file once.
    assert writes == [
        .25, .25, .5, .5, .5, 1, 1, 1, 2, 2, 2, 4, 4, 4, 4,
        4, 2, 2, 1, 1, .5, .5, None,
    ]
    assert catalog.WritePressure("offline").retry_floor == .25


@pytest.mark.parametrize("operation", ["publish", "maintain", "resume-purge"])
@pytest.mark.parametrize("failed", [False, True])
def test_checkpoint_inherits_closed_breaker_floor(
    monkeypatch, checkpoint_storage, operation, failed
):
    client, _, _ = timed(monkeypatch, [ok()] * 12, [2] * 12)

    def work(*args, **kwargs):
        for _ in range(12):
            client.cleanup_query("SELECT 1", [])
        assert client.pressure().retry_floor == 4 and client.pressure().open_until is None
        assert catalog.WritePressure("offline").retry_floor == 4
        if failed:
            raise RuntimeError("operation failed")

    with monkeypatch.context() as step:
        step.setattr(client, operation.replace("-", "_"), work)
        step.setattr(client, "report", lambda *args: None)
        args = [operation, "--handoff", "receipt"] if operation == "maintain" else [operation]
        if failed:
            with pytest.raises(RuntimeError, match="operation failed"):
                invoke(step, client, *args)
        else:
            invoke(step, client, *args)
    fresh = checkpoint_client(monkeypatch, checkpoint_storage, [httpx.Response(503), ok()])
    waits = []
    monkeypatch.setattr(catalog.time, "sleep", waits.append)
    fresh.checkpoint()
    assert waits == [4] and fresh.http.calls == 2


def test_clean_batches_replace_inherited_floor(monkeypatch, checkpoint_storage):
    client, _, _ = timed(monkeypatch, [ok()] * 3, [2] * 3)
    for _ in range(3):
        client.cleanup_query("SELECT 1", [])
    client.close()
    assert catalog.WritePressure("other").retry_floor == .25
    with monkeypatch.context() as scope:
        scope.setenv("GITHUB_RUN_ATTEMPT", "3")
        assert catalog.WritePressure("offline").retry_floor == .25
    for _ in range(2):
        fresh, _, _ = timed(monkeypatch, [ok()], [0])
        assert fresh.pressure().retry_floor == .5
        fresh.cleanup_query("SELECT 1", [])
        fresh.close()
    recovered = catalog.WritePressure("offline")
    assert recovered.retry_floor == .25 and recovered.defer_retention


def maintenance_receipt(open_until=None):
    return {
        "published": True, "run_id": os.getenv("GITHUB_RUN_ID"),
        "attempt": os.getenv("GITHUB_RUN_ATTEMPT"),
        "open_until": open_until, "congested": 0, "interval": 4,
    }


@pytest.mark.parametrize("key", ["interval", "overload_interval"])
@pytest.mark.parametrize("value", [0, .249, .375, 3, 4.001, True, "1", None])
def test_invalid_floor_preserves_handoff(monkeypatch, checkpoint_storage, tmp_path, key, value):
    prior = catalog.WritePressure("offline")
    prior.inherited_deferral = True
    prior.last_finish = 98
    setattr(prior, key, value)
    prior.save_pacing()
    handoff = tmp_path / "handoff"
    handoff.write_text(json.dumps(maintenance_receipt()))
    client, waits, _ = timed(monkeypatch, [httpx.Response(503), ok()], [0, 0])
    state = client.pressure()
    restored = state.inherited_pacing, state.last_finish, state.defer_retention
    with pytest.raises(ValueError, match="Stale publication handoff"):
        client.maintain(handoff)
    assert waits == [4]
    assert restored == (False, None, False)


@pytest.mark.parametrize("interval,overload_floor,clean,defer", [
    (1, 4, 1, True), (.25, .25, 0, False), (.5, .25, 0, False), (.25, .5, 0, False),
])
def test_impossible_pacing_snapshot(checkpoint_storage, interval, overload_floor, clean, defer):
    prior = catalog.WritePressure("offline")
    prior.inherited_deferral = True
    prior.interval, prior.overload_interval, prior.clean = interval, overload_floor, clean
    prior.save_pacing()
    assert prior.circuit_path is not None
    path = prior.circuit_path.with_suffix(".pacing")
    path.write_text(json.dumps({**json.loads(path.read_bytes()), "defer": defer}))
    assert not catalog.WritePressure("offline").inherited_pacing


def test_baseline_slow_streak_can_restore_without_deferral(checkpoint_storage):
    prior = catalog.WritePressure("offline")
    prior.slow = 2
    prior.save_pacing()
    state = catalog.WritePressure("offline")
    assert state.inherited_pacing and state.slow == 2 and not state.defer_retention


@pytest.mark.parametrize("floor", [.25, .5, 1, 2, 4])
def test_valid_pacing_floors(checkpoint_storage, floor):
    prior = catalog.WritePressure("offline")
    prior.interval = prior.overload_interval = floor
    prior.inherited_deferral = True
    prior.save_pacing()
    state = catalog.WritePressure("offline")
    assert state.inherited_pacing and state.interval == state.overload_interval == floor


def test_first_maintenance_read_retries_at_inherited_interval(monkeypatch, tmp_path):
    handoff = tmp_path / "handoff"
    handoff.write_text(json.dumps(maintenance_receipt()))
    obj, waits, _ = timed(monkeypatch, [httpx.Response(503), ok()], [0, 0])
    with pytest.raises(ValueError, match="Stale publication handoff"):
        obj.maintain(handoff)
    assert waits == [4] and obj.http.calls == 2


@pytest.mark.parametrize("elapsed,expected,maintenance", [
    (13, [47], False), (63, [], False), (13, [47], True),
])
def test_fresh_checkpoint_waits_and_probes_once_then_saves_progress(
    monkeypatch, tmp_path, checkpoint_storage, elapsed, expected, maintenance
):
    storage = checkpoint_storage
    obj, waits, now = timed(monkeypatch, [httpx.Response(503)] * 5, [0] * 5)
    with pytest.raises(RuntimeError, match="exhausted"):
        obj.insert_rows([[1]])
    now[0] += elapsed
    waits.clear()

    def fresh(responses):
        client = checkpoint_client(monkeypatch, storage, responses)

        def sleep(delay):
            assert client.http.calls == 0
            waits.append(delay)
            now[0] += delay

        monkeypatch.setattr(catalog.time, "sleep", sleep)
        return client

    for key in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "GITHUB_JOB"):
        with monkeypatch.context() as scope:
            scope.setenv(key, "other")
            fresh([ok()]).sql("SELECT 1")
    assert waits == []
    failed = fresh([httpx.Response(503), ok()])
    with pytest.raises(RuntimeError, match="exhausted"):
        if maintenance:
            # Reusing a publication receipt cannot shorten a newer cooldown.
            handoff = tmp_path / "handoff"
            receipt = maintenance_receipt(now[0] - 1)
            handoff.write_text(json.dumps(receipt))
            failed.maintain(handoff)
        else:
            failed.checkpoint()
    assert waits == expected and failed.http.calls == 1
    assert checkpoint.MANIFEST_KEY not in storage.objects
    now[0] += 10
    recovered = fresh([ok()])
    recovered.checkpoint()
    assert waits == [*expected, 50] and recovered.http.calls == 1
    manifest = json.loads(storage.objects[checkpoint.MANIFEST_KEY])
    assert "internal/cache/progress.json" in manifest["files"]
    normal = publisher(monkeypatch, [httpx.Response(503), ok()])
    assert normal.sql("SELECT 1") == [0] and normal.http.calls == 2
