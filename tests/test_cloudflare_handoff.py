import json
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from test_cloudflare_api_retries import Client
from test_cloudflare_catalog import MemoryCloud, archive, catalog, release

from scripts import cloudflare_catalog as module
from scripts.notify_catalog_update import capture


def invoke(monkeypatch, obj, *args):
    monkeypatch.setattr(module, "Cloud", lambda: obj)
    monkeypatch.setattr("sys.argv", ["catalog", *map(str, args)])
    module.main()


@pytest.fixture
def publisher(tmp_path, monkeypatch):
    monkeypatch.setattr(module, "ROOT", tmp_path)
    monkeypatch.setenv("GITHUB_RUN_ID", "123")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "outputs"))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))
    catalog(tmp_path)
    return MemoryCloud(tmp_path)


def test_activation_survives_process_loss_and_resumes(publisher, tmp_path, monkeypatch):
    handoff = tmp_path / "handoff"
    marker = tmp_path / "internal/cache/source-removals.json"
    marker.write_text('["https://github.com/owner/removed"]')
    publisher.pressure().overloaded()
    invoke(monkeypatch, publisher, "publish", "--handoff", handoff)
    active = publisher.active()
    assert publisher.document(active)["source_purge_pending"]
    receipt = json.loads(publisher.get("receipts/latest-activation.json"))
    assert receipt["generation"] == active["generation"] and receipt["published"] is True
    assert receipt["run_id"] == "123" and receipt["attempt"] == "2"
    assert "activated=true" in (tmp_path / "outputs").read_text()
    activation = (tmp_path / "summary").read_text()
    assert "Removed-source cleanup was **pending** at activation" in activation
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "maintenance"))
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path))  # Unwritable as a file.
    fresh = MemoryCloud(tmp_path)
    fresh.objects.update(publisher.objects)
    publisher.database.backup(fresh.database)
    monkeypatch.setattr(fresh, "read_records", lambda doc: pytest.fail("full purge inventory"))
    invoke(monkeypatch, fresh, "maintain", "--handoff", handoff)
    assert not fresh.document(active)["source_purge_pending"]
    assert not marker.exists()
    assert fresh.publication_metrics["publication_outcome"]["retention"] == "deferred"
    assert fresh.publication_metrics["publication_outcome"]["source_purge"] == "completed"
    assert "Removed-source cleanup: **completed**" in (tmp_path / "maintenance").read_text()


@pytest.mark.parametrize("field,value", [("published", 1), ("run_id", "122"), ("attempt", "1")])
def test_stale_identity_cannot_import_pressure_or_query_d1(
    publisher, tmp_path, monkeypatch, field, value
):
    handoff = tmp_path / "handoff"
    publisher.pressure().overloaded()
    publisher.pressure().open_until = module.time.monotonic() + 180
    invoke(monkeypatch, publisher, "publish", "--handoff", handoff)
    receipt = json.loads(handoff.read_bytes())
    receipt[field] = value
    handoff.write_bytes(module.encode(receipt))

    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("GITHUB_JOB", "catalog")
    fresh = MemoryCloud(tmp_path)
    pressure = module.WritePressure("catalog-db")
    monkeypatch.setattr(fresh, "_pressure", pressure, raising=False)
    calls = []
    monkeypatch.setattr(fresh, "sql", lambda *args: calls.append(args) or [])
    with pytest.raises(ValueError, match="handoff"):
        invoke(monkeypatch, fresh, "maintain", "--handoff", handoff)
    reloaded = module.WritePressure("catalog-db")
    assert not reloaded.inherited_pacing
    assert not reloaded.defer_retention
    assert not pressure.pause_pending and pressure.open_until is None
    assert calls == []


def test_stale_handoff_cannot_authorize_cleanup(publisher, tmp_path, monkeypatch):
    handoff = tmp_path / "handoff"
    invoke(monkeypatch, publisher, "publish", "--handoff", handoff)
    monkeypatch.setattr(publisher, "finish_source_purge", lambda doc: pytest.fail("purge"))
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "3")
    with pytest.raises(ValueError, match="handoff"):
        invoke(monkeypatch, publisher, "maintain", "--handoff", handoff)
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    publisher.sql("UPDATE catalog_state SET active_seq=NULL WHERE id=1")
    with pytest.raises(ValueError, match="handoff"):
        invoke(monkeypatch, publisher, "maintain", "--handoff", handoff)


def test_handoff_rejects_new_local_removal(publisher, tmp_path, monkeypatch):
    publisher.publish()
    archive(tmp_path, [release(1, body="Updated notes")])
    handoff = tmp_path / "handoff"
    invoke(monkeypatch, publisher, "publish", "--handoff", handoff)
    generations = publisher.sql("SELECT * FROM catalog_generations ORDER BY seq")
    assert len(generations) == 2
    objects = publisher.objects.copy()
    marker = tmp_path / "internal/cache/source-removals.json"
    body = b'["https://github.com/owner/removed"]'
    marker.write_bytes(body)
    with pytest.raises(ValueError, match="handoff"):
        invoke(monkeypatch, publisher, "maintain", "--handoff", handoff)
    assert marker.read_bytes() == body
    assert publisher.sql("SELECT * FROM catalog_generations ORDER BY seq") == generations
    assert publisher.objects == objects
    assert publisher.publication_metrics["publication_outcome"]["source_purge"] == "pending"


def test_output_collision_prevents_activation(publisher, tmp_path, monkeypatch):
    handoff = tmp_path / "handoff"
    alias = tmp_path / "alias"
    alias.symlink_to(handoff)
    with pytest.raises(ValueError, match="handoff"):
        invoke(monkeypatch, publisher, "publish", "--handoff", handoff,
               "--notification-output", alias)
    assert publisher.active() is None
    assert not handoff.exists() and not publisher.objects


@pytest.mark.parametrize("interrupt", [False, True])
def test_failed_handoff_preserves_notification_and_purge(
    publisher, tmp_path, monkeypatch, interrupt
):
    handoff = tmp_path / "handoff"
    notification = tmp_path / "notification"
    marker = tmp_path / "internal/cache/source-removals.json"
    marker.write_text('["https://github.com/owner/removed"]')
    expected = capture(tmp_path)
    write = module.atomic_write

    def fail(path, body):
        if path == handoff:
            assert publisher.document(publisher.active())["source_purge_pending"]
            raise OSError("handoff unavailable")
        write(path, body)

    monkeypatch.setattr(module, "atomic_write", fail)
    monkeypatch.setattr(publisher, "prune", lambda *a, **kw: pytest.fail("retention"))
    purge = publisher.purge_record_versions

    def unavailable(sequence):
        raise OSError("purge unavailable")

    if interrupt:
        monkeypatch.setattr(publisher, "purge_record_versions", unavailable)
    with pytest.raises(OSError, match="purge unavailable" if interrupt else "handoff unavailable"):
        invoke(monkeypatch, publisher, "publish", "--handoff", handoff,
               "--notification-output", notification)
    assert json.loads(notification.read_bytes()) == expected
    if interrupt:
        assert "Removed-source cleanup is **pending**" in (tmp_path / "summary").read_text()
        assert publisher.document(publisher.active())["source_purge_pending"]
        assert marker.exists()
        monkeypatch.setattr(publisher, "purge_record_versions", purge)
        invoke(monkeypatch, publisher, "resume-purge")
    assert not marker.exists()
    assert not publisher.document(publisher.active())["source_purge_pending"]
    assert "activated=true" in (tmp_path / "outputs").read_text()


@pytest.mark.parametrize("trigger", [
    "SELECT * FROM catalog_generations", "SELECT g.* FROM catalog_state",
    "SELECT DISTINCT json_extract", "SELECT rowid, CASE", "DELETE FROM catalog_records",
])
def test_retention_pressure_stops_only_before_first_delete(
    publisher, tmp_path, monkeypatch, trigger
):
    monkeypatch.setenv("CATALOG_RETENTION_GENERATIONS", "2")
    publisher.publish()
    oldest = publisher.active()["manifest_key"]
    archive(tmp_path, [release(1, body="second")])
    publisher.publish()
    archive(tmp_path, [release(1, body="third")])
    handoff = tmp_path / "handoff"
    publisher.publish(handoff=handoff)
    objects = publisher.objects.copy()
    sql = publisher.sql
    calls = []
    monkeypatch.setattr(module.time, "sleep", lambda seconds: None)

    def responses(statement, params):
        yield httpx.Response(429, json={"errors": [{"code": 7429}]})
        yield httpx.Response(200, json={"success": True, "result": [
            {"success": True, "results": sql(statement, params)}
        ]})

    def retry(statement, params=()):
        if calls or statement.startswith("SELECT * FROM catalog_generations"):
            calls.append(statement)
            if statement.startswith(trigger) and not hasattr(publisher, "http"):
                publisher.http = Client(responses(statement, params))
                return module.Cloud.sql(publisher, statement, params)
        return sql(statement, params)

    monkeypatch.setattr(publisher, "sql", retry)
    publisher.maintain(handoff)
    assert publisher.http.calls == 2
    outcome = publisher.publication_metrics["publication_outcome"]
    if trigger.startswith("SELECT"):
        assert calls[-1].startswith(trigger)
        assert outcome["retention"] == "deferred"
        assert publisher.transfers().metrics["d1_retention_deferrals"] == 1
        assert publisher.objects == objects
        assert publisher.pressure().defer_retention
        publisher.prune("PRUNE")
    else:
        assert outcome["retention"] == "completed"
    assert oldest not in publisher.objects
    retained = sql("SELECT * FROM catalog_generations")
    assert len(retained) == 2
    for row in retained:
        publisher.verify_database(row["seq"], publisher.document(row))


def test_split_retention_failure_allows_delivery(publisher, tmp_path, monkeypatch, capsys):
    handoff = tmp_path / "handoff"
    invoke(monkeypatch, publisher, "publish", "--handoff", handoff)

    def fail(*args, **kwargs):
        raise RuntimeError("retention unavailable")

    monkeypatch.setattr(publisher, "prune", fail)
    invoke(monkeypatch, publisher, "maintain", "--handoff", handoff)
    assert "Removed-source cleanup: **not required**" in (tmp_path / "summary").read_text()
    assert "Retention cleanup: **failed**" in (tmp_path / "summary").read_text()
    assert "::warning::" in capsys.readouterr().out


def test_split_purge_failure_blocks_delivery(publisher, tmp_path, monkeypatch):
    handoff = tmp_path / "handoff"
    marker = tmp_path / "internal/cache/source-removals.json"
    marker.write_text('["https://github.com/owner/removed"]')
    invoke(monkeypatch, publisher, "publish", "--handoff", handoff)

    def fail(sequence):
        raise RuntimeError("purge unavailable")

    monkeypatch.setattr(publisher, "purge_record_versions", fail)
    with pytest.raises(RuntimeError, match="purge unavailable"):
        invoke(monkeypatch, publisher, "maintain", "--handoff", handoff)
    assert publisher.document(publisher.active())["source_purge_pending"]
    summary = (tmp_path / "summary").read_text()
    assert "Removed-source cleanup is **pending**" in summary
    assert "Removed-source cleanup: **completed**" not in summary


def test_maintenance_rejects_ambiguous_purge_state(publisher, tmp_path, monkeypatch):
    publisher.publish()
    active = publisher.active()
    document = publisher.document(active)
    document["source_purge_pending"] = 1
    publisher.put(active["manifest_key"], module.encode(document))
    handoff = tmp_path / "handoff"
    publisher.record_activation(document, handoff)
    with pytest.raises(ValueError, match="purge state"):
        invoke(monkeypatch, publisher, "maintain", "--handoff", handoff)


@pytest.mark.parametrize("operation", ["resume-purge", "publish", "finish_source_purge"])
@pytest.mark.parametrize("pending", [1, "false", 0, None])
def test_rejects_ambiguous_purge_before_writes(publisher, monkeypatch, operation, pending):
    publisher.publish()
    active = publisher.active()
    document = publisher.document(active)
    document["source_purge_pending"] = pending
    publisher.put(active["manifest_key"], module.encode(document))
    objects = publisher.objects.copy()
    monkeypatch.setattr(publisher, "replayable_write", lambda *args: pytest.fail("D1 write"))
    with pytest.raises(ValueError, match="purge state"):
        if operation == "finish_source_purge":
            publisher.finish_source_purge(document)
        else:
            invoke(monkeypatch, publisher, operation)
    assert publisher.objects == objects


def test_resume_purge_only_finishes_pending_work(publisher, tmp_path, monkeypatch):
    publisher.publish()
    active = publisher.active()
    doc = publisher.document(active)
    doc["source_purge_pending"] = True
    publisher.put(active["manifest_key"], module.encode(doc))
    invoke(monkeypatch, publisher, "resume-purge")
    assert not publisher.document(active)["source_purge_pending"]
    monkeypatch.setattr(publisher, "finish_source_purge", lambda doc: pytest.fail("purge"))
    invoke(monkeypatch, publisher, "resume-purge")
    del doc["source_purge_pending"]
    publisher.put(active["manifest_key"], module.encode(doc))
    invoke(monkeypatch, publisher, "resume-purge")
    assert publisher.document(active) == doc


def test_handoff_preserves_circuit_before_first_query(publisher, tmp_path, monkeypatch):
    handoff = tmp_path / "handoff"
    pressure = publisher.pressure()
    pressure.open_until = module.time.monotonic() + 180
    pressure.pause_pending = True
    invoke(monkeypatch, publisher, "publish", "--handoff", handoff)
    monkeypatch.setattr(publisher, "_pressure", module.WritePressure())
    active = publisher.active

    def check():
        assert publisher.pressure().open_until == pressure.open_until
        assert publisher.pressure().pause_pending
        return active()

    monkeypatch.setattr(publisher, "active", check)
    invoke(monkeypatch, publisher, "maintain", "--handoff", handoff)


def test_receipt_outage_does_not_block_cleanup(publisher, tmp_path, monkeypatch):
    handoff = tmp_path / "handoff"
    put = publisher.put

    def fail(key, body):
        if key.startswith("receipts/"):
            raise OSError("offline")
        put(key, body)

    monkeypatch.setattr(publisher, "put", fail)
    invoke(monkeypatch, publisher, "publish", "--handoff", handoff)
    assert publisher.transfers().metrics["activation_receipt_failures"] == 1
    invoke(monkeypatch, publisher, "maintain", "--handoff", handoff)
    assert publisher.publication_metrics["publication_outcome"]["source_purge"] == "not required"


def test_maintenance_rejects_changed_manifest(publisher, tmp_path, monkeypatch):
    handoff = tmp_path / "handoff"
    invoke(monkeypatch, publisher, "publish", "--handoff", handoff)
    active = publisher.active()
    doc = publisher.document(active)
    doc["source_purge_pending"] = True
    publisher.put(active["manifest_key"], module.encode(doc))
    with pytest.raises(ValueError, match="changed"):
        invoke(monkeypatch, publisher, "maintain", "--handoff", handoff)
    assert publisher.document(active)["source_purge_pending"]


def test_monitor_covers_publisher_and_maintenance(publisher, tmp_path, monkeypatch):
    events = []

    @contextmanager
    def monitor():
        events.append("start")
        try:
            yield
        finally:
            events.append("stop")

    monkeypatch.setitem(sys.modules, "scripts.cloudflare_resources",
                        SimpleNamespace(monitor_resources=monitor))
    path = tmp_path / "handoff"
    invoke(monkeypatch, publisher, "resume-purge")
    invoke(monkeypatch, publisher, "publish", "--handoff", path)
    invoke(monkeypatch, publisher, "maintain", "--handoff", path)
    assert events == ["start", "stop"] * 3


def test_workflow_separates_activation_from_maintenance():
    path = Path(__file__).resolve().parents[1] / ".github/workflows/catalog-updater.yml"
    job = path.read_text().split("  cloudflare:", 1)[1]
    assert job.index("resume-purge") < job.index("cloudflare_catalog publish")
    assert job.index("Notify cloud") < job.index("cloudflare_catalog maintain")
    assert job.count('--handoff "$RUNNER_TEMP/catalog-handoff.json"') == 2
    assert "steps.maintenance.outputs" not in job
    upload = job.split("Upload catalog for Pages", 1)[1].split("- name:", 1)[0]
    assert "if-no-files-found: error" in upload
    assert "steps.publish.outcome == 'success' && !cancelled() &&" in upload
    assert "steps.maintenance.outcome == 'success' &&" in upload
    assert "continue-on-error" not in job.split("id: maintenance", 1)[1].split("uses:", 1)[0]
    checkpoint = job.split("Save resumable progress, including on failure", 1)[1].split(
        "run: python -m scripts.cloudflare_catalog checkpoint", 1
    )[0]
    assert "CATALOG_PURGE_COMPLETE: ${{ steps.maintenance.outcome == 'success' }}" in checkpoint
    assert "continue-on-error" not in checkpoint
    pages = path.with_name("catalog-pages.yml").read_text()
    assert "github.event.workflow_run.conclusion == 'success'" in pages
