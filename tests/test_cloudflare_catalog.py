import json
import sqlite3
from pathlib import Path

import pytest
from test_generate_database import db, fixture

from scripts import cloudflare_catalog as cloud
from scripts.release_archive import reconcile_archive

SOURCE = "https://github.com/owner/demo"


def archive(root, releases):
    path = root / "config/sources.json"
    inventory = json.loads(path.read_text()) if path.exists() else {"demo": {"patches": SOURCE}}
    return reconcile_archive(
        root, inventory, {SOURCE.lower(): releases, "https://gitlab.com/team/empty": []}
    )


def release(index, **extra):
    return {
        "id": index,
        "tag_name": "v" + str(index),
        "body": "# Notes\n\n**original**",
        "published_at": "2026-01-01T00:00:00Z",
        "prerelease": index % 2 == 1,
        "assets": [
            {"name": "patch.rvp", "browser_download_url": "https://test/patch.rvp", "size": 123}
        ],
        **extra,
    }


@pytest.mark.parametrize("operation", ["insert", "expire"])
def test_d1_encodes_each_fragment_once_at_byte_boundary(tmp_path, monkeypatch, operation):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    encode = cloud.encode
    encoded, writes = [], []

    def tracked(value):
        encoded.append(value)
        return encode(value)

    monkeypatch.setattr(cloud, "encode", tracked)
    monkeypatch.setattr(memory, "bulk_write", lambda sql, params: writes.append(params))

    def row(key):
        return ("app", key, 4, '{"a":"🌐"}', "hash") if operation == "insert" else ("app", key)

    first = row('é"\n')
    padding = 512_000 - 2 - len(encode(first)) - len(encode(row(""))) - 2
    exact = row("x" * padding)
    over = row("y" * (padding + 1))
    huge = row("z" * 512_000)
    rows = [first, exact, first, over, huge]
    if operation == "insert":
        memory.insert_rows(rows, repair=True)
        expected = [[encode(batch).decode()] for batch in ([first, exact], [first], [over])]
        expected.append(huge)
    else:
        memory.expire_rows(4, rows)
        expected = [
            [4, encode(batch).decode()] for batch in ([first, exact], [first], [over], [huge])
        ]
    assert writes == expected
    assert len(encoded) == len(rows)
    assert encoded == rows


def test_full_metadata_survives_deletion_edits_and_source_removal(tmp_path):
    first = archive(tmp_path, [release(index) for index in range(237)])
    assert len(first["releases"]) == 237
    row = next(row for row in first["releases"].values() if row["upstream_id"] == "1")
    identity = row["id"]
    edited = archive(tmp_path, [release(1, body="# Edited\nExact text", prerelease=False)])
    assert edited["releases"][identity]["changelog"] == "# Edited\nExact text"
    assert not edited["releases"][identity]["is_prerelease"]
    assert sum(row["availability"] == "unavailable" for row in edited["releases"].values()) == 236
    removed = reconcile_archive(tmp_path, {}, {})
    assert removed == {"releases": {}, "sources": {}}


def test_failed_inventory_preserves_history_and_unchanged_release_hash(tmp_path):
    first = archive(tmp_path, [release(1)])
    second = archive(tmp_path, [release(1)])
    assert first["releases"] == second["releases"]
    assert first["sources"] == second["sources"]
    failed = reconcile_archive(tmp_path, {"demo": {"patches": SOURCE}}, {})
    assert failed["releases"] == first["releases"]
    assert failed["sources"][SOURCE]["status"] == "incomplete"


class MemoryCloud(cloud.Cloud):
    def __init__(self, root):
        self.database = sqlite3.connect(":memory:")
        self.database.row_factory = sqlite3.Row
        migrations = Path(__file__).resolve().parents[1] / "worker/migrations"
        for migration in sorted(migrations.glob("*.sql")):
            self.database.executescript(migration.read_text(encoding="utf-8"))
        from types import SimpleNamespace

        self.objects = {}
        self.bucket = "test"
        self.s3 = SimpleNamespace(
            get_paginator=lambda name: SimpleNamespace(
                paginate=lambda **kwargs: [{"Contents": [{"Key": key} for key in self.objects]}]
            ),
            delete_object=lambda **kwargs: self.objects.pop(kwargs["Key"], None),
            delete_objects=lambda **kwargs: {
                "Deleted": [
                    self.objects.pop(row["Key"], None) for row in kwargs["Delete"]["Objects"]
                ]
            },
        )
        self.fail_insert = False
        self.inserts = 0

    def sql(self, sql, params=()):
        if sql.startswith("INSERT INTO catalog_records"):
            if self.fail_insert:
                raise RuntimeError("Interrupted import")
            self.inserts += 1
        cursor = self.database.execute(sql, params)
        self.database.commit()
        return [dict(row) for row in cursor.fetchall()]

    def cleanup_query(self, statement, params):
        return self.sql(statement, params)

    def put(self, key, body):
        self.objects[key] = body

    def get(self, key):
        return self.objects[key]


def catalog(root):
    fixture(root)
    # This fixture has another configured source without a bundle.
    inventory = json.loads((root / "config/sources.json").read_text())
    releases = {SOURCE: [release(1)], "https://gitlab.com/team/empty": []}
    reconcile_archive(root, inventory, releases)
    db.build_database(root)


def test_publish_is_incremental_verified_and_atomic(tmp_path, monkeypatch):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    memory.publish()
    first = memory.active()
    assert memory.document(first)["patch_indexes_aligned"] is True
    insert_count = memory.inserts
    memory.publish()
    assert memory.active() == first
    assert memory.inserts == insert_count
    archive(tmp_path, [release(1, body="Changed original notes")])
    memory.fail_insert = True
    with pytest.raises(RuntimeError, match="Interrupted"):
        memory.publish()
    assert memory.active() == first
    memory.fail_insert = False
    memory.publish()
    assert memory.active()["seq"] > first["seq"]
    assert memory.document(memory.active())["complete"]
    assert (
        memory.sql(
            "SELECT COUNT(*) AS n FROM catalog_records WHERE kind='history_release'"
            " AND to_seq IS NULL"
        )[0]["n"]
        == 1
    )


def test_publication_detects_changed_public_patch_inventory(tmp_path, monkeypatch):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    reconcile = cloud.reconcile_retained_records

    def changed(records):
        rows = reconcile(records)
        key, = (key for key in rows if key[0] == "patch")
        rows[key] = {**rows[key], "name": "Updated name"}
        return rows

    monkeypatch.setattr(cloud, "reconcile_retained_records", changed)
    memory.publish()
    assert memory.document(memory.active())["patch_indexes_aligned"] is False


def test_renamed_upstream_release_does_not_keep_the_old_tags_bundle(tmp_path, monkeypatch):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    memory.publish()
    initial, = (item for item in memory.read_records(memory.document(memory.active()))
                if item["kind"] == "history_release")
    assert len(initial["data"]["bundle_ids"]) == 1

    archive(tmp_path, [release(1, tag_name="v2"), release(2, tag_name="v1")])
    memory.publish()
    published = memory.read_records(memory.document(memory.active()))
    rows = {item["data"]["tag"]: item for item in published if item["kind"] == "history_release"}
    assert rows["v2"]["key"] == initial["key"]
    for field in ("bundle_ids", "runtimes", "bundle_types"):
        assert rows["v2"]["data"][field] == []
        assert rows["v1"]["data"][field] == initial["data"][field]


@pytest.mark.parametrize(("reuse_url", "same_bytes", "old_digest"), [
    (False, False, False), (True, False, False), (True, True, True), (True, True, False),
])
def test_publish_separates_cached_bundles_after_tag_recreation(
    tmp_path, monkeypatch, reuse_url, same_bytes, old_digest
):
    from test_generate_database import write

    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    folder = fixture(tmp_path)
    latest = folder / "demo-latest-patches-bundle.json"
    raw = db.read_json(latest)
    old_url = raw["download_url"]
    new_url = old_url if reuse_url else "https://example.test/replacement.rvp"
    for upstream_id, url in ((1, old_url), (2, new_url)):
        prerelease = upstream_id == 2
        asset = {"browser_download_url": url}
        channel = {**raw, "download_url": url, "is_prerelease": prerelease}
        if same_bytes and (old_digest or prerelease):
            asset["digest"] = "sha256:" + "a" * 64
            if prerelease:
                # The older extraction predates the checksum in the channel cache.
                channel["provider_digest"] = asset["digest"]
        write(latest, channel)
        if prerelease:
            proof = folder / "demo-latest-extraction.json"
            write(proof, {
                **db.read_json(proof), "download_url": url,
                "file_hash": ("a" if same_bytes else "b") * 64,
            })
        publication = release(upstream_id, tag_name="v1", prerelease=prerelease, assets=[asset])
        archive(tmp_path, [publication])
        db.build_database(tmp_path, restore=False)
        memory.publish()

    published = memory.read_records(memory.document(memory.active()))
    bundles = {
        row["key"]: (row["data"]["download_url"], row["data"]["is_prerelease"])
        for row in published if row["kind"] == "bundle"
    }
    linked = {
        row["data"]["upstream_id"]: [bundles[key] for key in row["data"]["bundle_ids"]]
        for row in published if row["kind"] == "history_release"
    }
    assert linked == {"1": [(old_url, False)], "2": [(new_url, True)]}


def test_incomplete_inventory_and_corrupt_backup_cannot_publish(tmp_path, monkeypatch):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    memory.publish()
    first = memory.active()
    incomplete = reconcile_archive(tmp_path, {"demo": {"patches": SOURCE}}, {})
    assert incomplete["sources"][SOURCE]["status"] == "incomplete"
    with pytest.raises(ValueError, match="incomplete"):
        memory.publish()
    assert memory.active() == first
    document = memory.document(first)
    memory.objects["objects/" + document["record_blocks"][0]] = b"corrupt"
    with pytest.raises(ValueError, match="integrity"):
        memory.verify_document(document)


def test_incremental_publish_rejects_duplicate_previous_records(tmp_path, monkeypatch):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    memory.publish()
    active = memory.active()
    objects = set(memory.objects)
    iter_records = memory.iter_records

    def duplicate_record(document):
        rows = iter_records(document)
        first = next(rows)
        yield first
        yield from rows
        yield {**first, "data": {**first["data"], "conflicting": True}}

    monkeypatch.setattr(memory, "iter_records", duplicate_record)
    with pytest.raises(ValueError, match="duplicate record identities"):
        memory.publish()
    assert memory.active() == active
    assert memory.sql("SELECT * FROM catalog_generations") == [active]
    assert set(memory.objects) == objects


def test_publication_after_rollback_retains_tip_only_release(tmp_path, monkeypatch):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    memory.publish()
    first = memory.active()
    original = memory.document(first)
    archive(tmp_path, [release(1, body="rolled back edit"), release(2, body="tip only")])
    memory.publish()
    tip = memory.active()
    memory.restore_generation(first, original, "RESTORE")
    memory.download_catalog(original, refresh_inputs=True)
    archive(tmp_path, [release(3)])
    db.build_database(tmp_path)
    memory.publish()

    active = memory.active()
    assert active["seq"] > tip["seq"]
    document = memory.document(active)
    memory.verify_database(active["seq"], document)
    releases = {
        row["data"]["upstream_id"]: row["data"]
        for row in memory.read_records(document) if row["kind"] == "history_release"
    }
    assert set(releases) == {"1", "2", "3"}
    assert releases["1"]["changelog"] == release(1)["body"]
    assert releases["2"]["changelog"] == "tip only"
    assert releases["2"]["availability"] == "unavailable"
    assert not releases["2"]["is_latest"] and releases["2"]["channels"] == []
    assert releases["3"]["availability"] == "available"
    restored = json.loads(memory.refresh_entries(document)["internal/cache/history/archive.json"])
    retired = restored["releases"][releases["2"]["id"]]
    assert retired["availability"] == "unavailable"
    assert retired["last_verified_at"] == restored["sources"][SOURCE]["verified_at"]
    assert "is_latest" not in retired and "channels" not in retired

    # A checkpoint can contain new discovery work but still lack the release recovered at publish.
    archive(tmp_path, [release(3, body="Pending edit")])
    memory.checkpoint()
    memory.download_catalog(document, refresh_inputs=True)
    memory.restore_checkpoint()
    resumed = json.loads((tmp_path / "internal/cache/history/archive.json").read_bytes())
    assert resumed["releases"][releases["3"]["id"]]["changelog"] == "Pending edit"
    identity = releases["2"]["id"]
    assert resumed["releases"][identity] == restored["releases"][identity]
    seen = archive(tmp_path, [release(2, id=None)])
    assert seen["releases"][identity]["availability"] == "available"
    assert seen["releases"][identity]["first_seen_at"] == releases["2"]["first_seen_at"]


@pytest.fixture
def provisional_rollback(tmp_path, monkeypatch):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    fixture(tmp_path)
    archive(tmp_path, [])
    db.build_database(tmp_path)
    memory.publish()
    first = memory.active()
    original = memory.document(first)
    owner, = archive(tmp_path, [release(1)])["releases"]
    memory.publish()
    memory.restore_generation(first, original, "RESTORE")
    memory.download_catalog(original, refresh_inputs=True)
    archive(tmp_path, [release(1, id=None, body="Published notes")])
    db.build_database(tmp_path, restore=False)
    return memory, owner


@pytest.mark.parametrize("failed_retry", [False, True])
def test_checkpoint_retires_replaced_owner_after_rollback(
    tmp_path, provisional_rollback, failed_retry
):
    memory, owner = provisional_rollback
    memory.publish()
    document = memory.document(memory.active())
    path = "internal/cache/history/archive.json"
    assert db.read_json(tmp_path / path) == json.loads(memory.refresh_entries(document)[path])

    # A notes-only edit must survive even when the next scan reuses the tag.
    archive(tmp_path, [release(1, id=None, body="Edited notes")])
    successor = release(2, tag_name="v1", body="New owner")
    state = archive(tmp_path, [successor])["sources"][SOURCE]
    if failed_retry:
        archive(tmp_path, None)
    memory.checkpoint()
    memory.download_catalog(document, refresh_inputs=True)
    memory.restore_checkpoint()
    restored = db.read_json(tmp_path / path)
    assert restored["sources"][SOURCE]["status"] == ("incomplete" if failed_retry else "complete")
    rows = restored["releases"]
    assert rows[owner]["availability"] == "unavailable"
    assert rows[owner]["last_verified_at"] == state["verified_at"]
    assert rows[owner]["changelog"] == "Edited notes"
    current, = (row for row in rows.values() if row["availability"] == "available")
    assert current["upstream_id"] == "2" and current["first_seen_at"] == state["verified_at"]
    assert archive(tmp_path, [successor])["releases"] == rows


def test_rollback_keeps_pending_scans_and_newer_local_edits(
    tmp_path, provisional_rollback, monkeypatch
):
    memory, _ = provisional_rollback
    path = tmp_path / "internal/cache/history/archive.json"
    pending = path.read_bytes()
    memory.fail_insert = True
    with pytest.raises(RuntimeError, match="Interrupted import"):
        memory.publish()
    assert path.read_bytes() == pending

    memory.fail_insert = False
    sql = memory.sql
    edits = []

    def edit_on_activation(statement, params=()):
        result = sql(statement, params)
        if statement.startswith("UPDATE catalog_state SET active_seq="):
            archive(tmp_path, [release(5, body="Independent edit")])
            edits.append(path.read_bytes())
        return result

    monkeypatch.setattr(memory, "sql", edit_on_activation)
    memory.publish()
    assert edits == [path.read_bytes()]


@pytest.mark.parametrize("existing_tag", [False, True])
def test_checkpoint_after_rollback_keeps_renamed_numbered_release(
    tmp_path, monkeypatch, existing_tag
):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    fixture(tmp_path)
    old = [release(1), release(2, id=None)] if existing_tag else [release(1)]
    initial = archive(tmp_path, old)["releases"]
    original, = (r for r in initial.values() if r["upstream_id"] == "1")
    db.build_database(tmp_path)
    memory.publish()
    first = memory.active()
    document = memory.document(first)
    archive(tmp_path, [release(1, tag_name="v2")])
    memory.publish()
    memory.restore_generation(first, document, "RESTORE")
    memory.download_catalog(document, refresh_inputs=True)

    fresh = old[1] if existing_tag else release(1, id=None, tag_name="v2", body="Updated notes")
    archive(tmp_path, [fresh])
    db.build_database(tmp_path, restore=False)
    memory.publish()
    active = memory.document(memory.active())
    path = "internal/cache/history/archive.json"
    expected = json.loads(memory.refresh_entries(active)[path])["releases"]
    assert expected.keys() == initial.keys()
    assert {k for k, r in expected.items() if r["availability"] == "available"} == {original["id"]}
    assert expected[original["id"]]["tag"] == "v2"
    memory.checkpoint()
    memory.download_catalog(active, refresh_inputs=True)
    memory.restore_checkpoint()
    assert json.loads((tmp_path / path).read_bytes())["releases"] == expected
    assert archive(tmp_path, [fresh])["releases"] == expected


@pytest.mark.parametrize("reused", [False, True])
def test_incomplete_rollback_preserves_renamed_release_lookup(tmp_path, monkeypatch, reused):
    from scripts.refresh_issues import record_issue

    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    fixture(tmp_path)
    owner, = archive(tmp_path, [release(1)])["releases"].values()
    initial = archive(tmp_path, [release(1), release(2)] if reused else [release(1)])
    db.build_database(tmp_path)
    memory.publish()
    first = memory.active()
    original = memory.document(first)
    archive(tmp_path, [release(1, tag_name="v2", body="Rolled back edit")])
    memory.publish()
    memory.restore_generation(first, original, "RESTORE")
    memory.download_catalog(original, refresh_inputs=True)
    archive(tmp_path, None)
    record_issue(tmp_path, SOURCE, "Release check", "HTTP 503")
    db.build_database(tmp_path, restore=False)
    memory.publish()

    document = memory.document(memory.active())
    memory.verify_database(memory.active()["seq"], document)
    memory.checkpoint()
    memory.download_catalog(document, refresh_inputs=True)
    memory.restore_checkpoint()
    path = tmp_path / "internal/cache/history/archive.json"
    restored = db.read_json(path)["releases"][owner["id"]]
    for field in ("tag", "version", "changelog", "raw_metadata", "last_verified_at"):
        assert restored[field] == owner[field]
    archive(tmp_path, [release(1, id=None, tag_name="v2", body="Fresh")])
    db.build_database(tmp_path, restore=False)
    memory.publish()
    active = memory.active()
    document = memory.document(active)
    memory.verify_database(active["seq"], document)
    rows = memory.history_archive(memory.read_records(document))["releases"]
    assert rows.keys() == initial["releases"].keys()
    current, = (row for row in rows.values() if row["availability"] == "available")
    assert current["id"] == owner["id"] and current["upstream_id"] == "1"
    assert current["first_seen_at"] == owner["first_seen_at"]
    assert current["changelog"] == "Fresh" and current["tag"] == "v2"
    assert "identity_tag" not in current
    assert restored["identity_tag"] == "v2"
    if reused:
        # Once the newer owner leaves v2, the previous owner can return by tag.
        moved = release(1, tag_name="v3")
        archive(tmp_path, [moved])
        returned = archive(tmp_path, [moved, release(2, id=None)])["releases"]
        assert returned.keys() == initial["releases"].keys()
        assert {r["tag"]: r["upstream_id"] for r in returned.values()} == {"v3": "1", "v2": "2"}


@pytest.mark.parametrize("transfers, order", [
    ((2, 1), (1, 2)),
    ((2, 1, None), (1, 2)),
    ((2, 3, 2), (2, 3, 1)),
    ((2, 1, 3), (3, 1, 2)),
])
def test_incomplete_rollback_preserves_reused_tag_order(tmp_path, monkeypatch, transfers, order):
    from datetime import UTC, datetime
    from unittest.mock import Mock

    from scripts import release_archive
    from scripts.refresh_issues import record_issue

    clock = Mock()
    monkeypatch.setattr(release_archive, "datetime", clock)
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    fixture(tmp_path)

    def scan(day, entries):
        clock.now.return_value = datetime(2026, 1, day, tzinfo=UTC)
        return archive(tmp_path, entries)["releases"]

    scan(1, [release(1, body="Original")])
    db.build_database(tmp_path)
    memory.publish()
    initial = scan(2, [])
    memory.publish()
    base = memory.active()
    original = memory.document(base)
    for day, number in enumerate(transfers, 3):
        entries = [] if number is None else [release(number, tag_name="v1", body=f"Tip {number}")]
        tip = scan(day, entries)
        memory.publish()

    def returning_owners():
        # Move each owner off v1 before asking who inherits the tag next.
        moved, owners = [], []
        for day, number in enumerate(order, 4):
            rows = scan(day * 2, [*moved, release(1, id=None, body="Fresh")])
            owner, = (r for r in rows.values()
                      if r["availability"] == "available" and r["tag"] == "v1")
            assert owner["upstream_id"] == str(number)
            owners.append(owner)
            moved.append(release(number, tag_name=f"moved-{number}"))
            scan(day * 2 + 1, moved)
        return owners

    scan(7, None)
    expected = returning_owners()
    memory.restore_generation(base, original, "RESTORE")
    memory.download_catalog(original, refresh_inputs=True)
    scan(7, None)
    record_issue(tmp_path, SOURCE, "Release check", "HTTP 503")
    db.build_database(tmp_path, restore=False)
    memory.publish()
    active = memory.active()
    document = memory.document(active)
    memory.verify_database(active["seq"], document)
    memory.checkpoint()
    memory.download_catalog(document, refresh_inputs=True)
    memory.restore_checkpoint()
    restored = db.read_json(tmp_path / "internal/cache/history/archive.json")["releases"]
    assert restored.keys() == tip.keys()
    for key, row in restored.items():
        prior = {**initial.get(key, tip[key]), "availability": "unavailable"}
        assert {k: v for k, v in row.items() if k != "identity_tag_fallback"} == prior
    assert returning_owners() == expected


@pytest.mark.parametrize("disabled", [True, False])
def test_rollback_does_not_reassign_releases_without_discovery(tmp_path, disabled):
    def records(data):
        rows = {("history_release", key): row for key, row in data["releases"].items()}
        rows["history_source", SOURCE] = data["sources"][SOURCE]
        return rows

    path = tmp_path / "internal/cache/history/archive.json"
    old = records(archive(tmp_path, [release(1, id=None)]))
    snapshot = path.read_bytes()
    archive(tmp_path, [release(1)])
    tip = records(archive(tmp_path, [release(1, tag_name="v2")]))
    path.write_bytes(snapshot)
    inventory = {"demo": {"patches": SOURCE, "disabled": disabled}}
    current = records(reconcile_archive(tmp_path, inventory, {}))
    assert current["history_source", SOURCE]["status"] == ("disabled" if disabled else "incomplete")
    retained = cloud.rollback_history(current, old, tip, {SOURCE})
    assert current.keys() == old.keys()
    key, = (key for key in old if key[0] == "history_release")
    assert current[key]["tag"] == "v1" and current[key]["availability"] == "available"
    assert retained[key]["upstream_id"] == "1"
    assert current[key]["upstream_id"] == "1"
    assert retained[key]["identity_tag"] == current[key]["identity_tag"] == "v2"


@pytest.mark.parametrize("extra", [False, True])
def test_rollback_preserves_ids_learned_across_discovery_runs(tmp_path, extra):
    def records(page):
        rows = archive(tmp_path, page)["releases"]
        return {("history_release", key): row for key, row in rows.items()}

    path = tmp_path / "internal/cache/history/archive.json"
    base = records([release(1, id=None)])
    snapshot = path.read_bytes()
    tip = records([release(1, id=None, body="Edited")] + ([release(3)] if extra else []))
    path.write_bytes(snapshot)
    records([release(1)])
    pending = records([release(2, tag_name="v1")])
    expected = pending.copy()
    retained = cloud.rollback_history(pending, base, tip, {SOURCE})
    assert pending == expected
    assert {row["upstream_id"] for row in pending.values()} == {"1", "2"}
    assert {row["upstream_id"] for row in retained.values()} == ({"3"} if extra else set())


@pytest.mark.parametrize("complete", [True, False])
def test_interrupted_rollback_cannot_reassign_a_published_number(tmp_path, monkeypatch, complete):
    from scripts.refresh_issues import record_issue

    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    fixture(tmp_path)
    key, = archive(tmp_path, [release(1, id=None)])["releases"]
    db.build_database(tmp_path)
    memory.publish()
    first = memory.active()
    original = memory.document(first)
    archive(tmp_path, [release(1)])
    memory.publish()
    memory.restore_generation(first, original, "RESTORE")
    memory.download_catalog(original, refresh_inputs=True)

    # The restored tag has no number. A checkpoint learns its successor's number
    # before a second scan either retires the successor or fails altogether.
    archive(tmp_path, [release(2, tag_name="v1")])
    memory.checkpoint()
    memory.download_catalog(original, refresh_inputs=True)
    memory.restore_checkpoint()
    if complete:
        archive(tmp_path, [])
    else:
        inventory = db.read_json(tmp_path / "config/sources.json")
        reconcile_archive(tmp_path, inventory, {"https://gitlab.com/team/empty": []})
        record_issue(tmp_path, SOURCE, "Release check", "HTTP 503")
    db.build_database(tmp_path, restore=False)
    memory.publish()
    active = memory.active()
    document = memory.document(active)
    memory.verify_database(active["seq"], document)
    path = "internal/cache/history/archive.json"
    published = json.loads(memory.refresh_entries(document)[path])["releases"]
    assert published[key]["upstream_id"] == "1"
    assert published[key]["availability"] == "unavailable"
    other, = (row for identity, row in published.items() if identity != key)
    assert other["upstream_id"] == "2"
    assert other["availability"] == ("unavailable" if complete else "available")
    memory.checkpoint()
    memory.download_catalog(document, refresh_inputs=True)
    memory.restore_checkpoint()
    assert db.read_json(tmp_path / path)["releases"] == published


@pytest.mark.parametrize("another_scan", [False, True])
def test_rollback_dates_an_unchanged_payload_when_its_owner_changes(
    tmp_path, monkeypatch, another_scan
):
    from datetime import UTC, datetime
    from unittest.mock import Mock

    from scripts import release_archive

    clock = Mock()
    clock.now.side_effect = [datetime(2026, 1, day, tzinfo=UTC) for day in range(1, 6)]
    monkeypatch.setattr(release_archive, "datetime", clock)

    def records(data):
        return {("history_release", key): row for key, row in data["releases"].items()}

    old = archive(tmp_path, [release(1, id=None)])
    archive(tmp_path, [release(1)])
    tip = archive(tmp_path, [release(1, id=2)])
    owner, = (r for r in tip["releases"].values() if r["upstream_id"] == "2")
    path = tmp_path / "internal/cache/history/archive.json"
    old["rollback"] = {"generations": ["first", "tip"], "scans": {}}
    path.write_text(json.dumps(old))
    current = archive(tmp_path, [release(1, id=None)])
    if another_scan:
        current = archive(tmp_path, [release(1, id=None), release(4)])
    scans = current["rollback"]["scans"]
    pending = records(current)
    cloud.rollback_history(pending, records(old), records(tip), {SOURCE}, scans=scans)
    rebound = pending["history_release", owner["id"]]
    assert rebound["upstream_id"] == "2"
    assert rebound["first_seen_at"] == owner["first_seen_at"]
    assert rebound["last_verified_at"] == scans[SOURCE][-1][0]
    assert rebound["first_seen_at"] <= rebound["last_verified_at"]


def test_rollback_retains_newer_verification_for_an_edited_payload(tmp_path, monkeypatch):
    from datetime import UTC, datetime
    from unittest.mock import Mock

    from scripts import release_archive

    clock = Mock()
    clock.now.side_effect = [datetime(2026, 1, day, tzinfo=UTC) for day in (1, 2, 4, 5)]
    monkeypatch.setattr(release_archive, "datetime", clock)
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    memory.publish()
    base = memory.active()
    original = memory.document(base)
    added, = (row for row in archive(tmp_path, [release(2)])["releases"].values()
              if row["upstream_id"] == "2")
    memory.publish()
    memory.restore_generation(base, original, "RESTORE")
    memory.download_catalog(original, refresh_inputs=True)
    archive(tmp_path, [release(2)])
    memory.checkpoint()
    memory.download_catalog(original, refresh_inputs=True)
    memory.restore_checkpoint()
    updated = "2026-01-05T00:00:00+00:00"
    archive(tmp_path, [release(2, body="Updated notes", updated_at=updated)])
    db.build_database(tmp_path, restore=False)
    memory.publish()
    document = memory.document(memory.active())
    path = "internal/cache/history/archive.json"
    row = json.loads(memory.refresh_entries(document)[path])["releases"][added["id"]]
    assert row["changelog"] == "Updated notes"
    assert row["first_seen_at"] == added["first_seen_at"]
    assert row["last_verified_at"] == updated


@pytest.mark.parametrize("returning_tag", ["v1", "v2"])
def test_empty_rollback_scan_preserves_tag_owner(tmp_path, monkeypatch, returning_tag):
    from datetime import UTC, datetime
    from unittest.mock import Mock

    from scripts import release_archive

    clock = Mock()
    monkeypatch.setattr(release_archive, "datetime", clock)
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    fixture(tmp_path)

    def scan(day, entries):
        clock.now.return_value = datetime(2026, 1, day, tzinfo=UTC)
        return archive(tmp_path, entries)["releases"]

    owner, = scan(1, [release(1, body="Original")])
    db.build_database(tmp_path)
    memory.publish()
    scan(2, [release(1, id=2)])
    memory.publish()
    base = memory.active()
    original = memory.document(base)
    scan(3, [release(1, tag_name=returning_tag, body="Newer")])
    memory.publish()
    direct = scan(4, [])
    returning = [release(1, id=None, tag_name=returning_tag)]
    expected = scan(5, returning)
    assert expected[owner]["availability"] == "available"

    memory.restore_generation(base, original, "RESTORE")
    memory.download_catalog(original, refresh_inputs=True)
    scan(4, [])
    db.build_database(tmp_path, restore=False)
    memory.publish()
    active = memory.active()
    document = memory.document(active)
    memory.verify_database(active["seq"], document)
    memory.checkpoint()
    memory.download_catalog(document, refresh_inputs=True)
    memory.restore_checkpoint()
    retired = db.read_json(tmp_path / "internal/cache/history/archive.json")["releases"]
    assert retired[owner]["changelog"] == "Original"
    assert retired[owner]["tag"] == "v1"
    assert {k: row["last_verified_at"] for k, row in retired.items()} == {
        k: row["last_verified_at"] for k, row in direct.items()
    }
    actual = scan(5, returning)
    assert actual[owner] == expected[owner]
    assert actual.keys() == expected.keys()


@pytest.mark.parametrize("renamed", [True, False])
def test_interrupted_rollback_keeps_the_last_numbered_tag(tmp_path, monkeypatch, renamed):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    fixture(tmp_path)
    archive(tmp_path, [release(1)] if renamed else [])
    db.build_database(tmp_path)
    memory.publish()
    first = memory.active()
    original = memory.document(first)
    archive(tmp_path, [release(1, tag_name="v2") if renamed else release(1, id=None)])
    memory.publish()
    fresh = release(1, id=None) if renamed else release(1, tag_name="v2")
    archive(tmp_path, [release(1)])
    expected = archive(tmp_path, [fresh])["releases"]
    memory.restore_generation(first, original, "RESTORE")
    memory.download_catalog(original, refresh_inputs=True)
    archive(tmp_path, [release(1)])
    memory.checkpoint()
    memory.download_catalog(original, refresh_inputs=True)
    memory.restore_checkpoint()
    archive(tmp_path, [fresh])
    db.build_database(tmp_path, restore=False)
    memory.publish()
    active = memory.active()
    document = memory.document(active)
    memory.verify_database(active["seq"], document)
    path = "internal/cache/history/archive.json"
    published = json.loads(memory.refresh_entries(document)[path])
    assert "rollback" not in published
    key, = expected
    assert set(published["releases"]) == {key}
    assert published["releases"][key]["upstream_id"] == "1"
    assert published["releases"][key]["tag"] == fresh["tag_name"]
    memory.checkpoint()
    memory.download_catalog(document, refresh_inputs=True)
    memory.restore_checkpoint()
    assert db.read_json(tmp_path / path) == published


def test_interrupted_rollback_retains_displaced_notes_and_bundle(tmp_path, monkeypatch):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    fixture(tmp_path)
    archive(tmp_path, [release(1)])
    db.build_database(tmp_path)
    memory.publish()
    first = memory.active()
    original = memory.document(first)
    renamed = release(1, tag_name="v2", body="Numbered release")
    archive(tmp_path, [renamed])
    memory.publish()
    memory.restore_generation(first, original, "RESTORE")
    memory.download_catalog(original, refresh_inputs=True)

    # Discovery against the restored generation assigns both tags the same key.
    interim = release(1, id=None, body="Independent tag")
    observed = archive(tmp_path, [interim])
    memory.checkpoint()
    memory.download_catalog(original, refresh_inputs=True)
    memory.restore_checkpoint()
    archive(tmp_path, [interim])
    archive(tmp_path, [renamed])
    db.build_database(tmp_path, restore=False)
    memory.publish()
    active = memory.active()
    document = memory.document(active)
    memory.verify_database(active["seq"], document)
    records = memory.read_records(document)
    bundle, = (item for item in records if item["kind"] == "bundle")
    rows = {r["data"]["tag"]: r["data"] for r in records if r["kind"] == "history_release"}
    assert set(rows) == {"v1", "v2"}
    assert rows["v1"]["upstream_id"] is None
    assert rows["v1"]["availability"] == "unavailable"
    assert rows["v1"]["changelog"] == "Independent tag"
    assert rows["v1"]["first_seen_at"] == observed["sources"][SOURCE]["verified_at"]
    assert rows["v1"]["bundle_ids"] == [bundle["key"]]
    assert rows["v1"]["bundle_types"] == [bundle["data"]["bundle_type"]]
    assert rows["v2"]["upstream_id"] == "1"
    assert rows["v2"]["availability"] == "available"
    assert rows["v2"]["changelog"] == "Numbered release"
    assert rows["v2"]["bundle_ids"] == []


@pytest.mark.parametrize("legacy", [False, True])
def test_retired_patch_recovers_original_restrictions(tmp_path, monkeypatch, legacy):
    from test_generate_database import write

    from scripts import notify_catalog_update as notify
    from scripts.release_history import save_history

    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    folder = fixture(tmp_path)
    inventory = db.read_json(tmp_path / "config/sources.json")
    page = [release(1, prerelease=False, assets=[{
        "name": "demo.rvp", "browser_download_url": "https://example.test/demo.rvp", "size": 123,
    }])]
    restrictions = {
        "A": {"com.any": None} if legacy else {"com.empty": []},
        "B": {"com.app": ["1.0"]},
        "C": [{"name": "com.mixed", "versions": None},
              {"name": "com.mixed", "versions": ["2.0"]}],
        "D": None,
    }
    if legacy:
        # Older backups have no original compatibility JSON once the public
        # patch shards have been removed.
        upload = memory.upload_records

        def without_compatibility(records, known, **kwargs):
            return upload(records, known)

        monkeypatch.setattr(memory, "upload_records", without_compatibility)

    for path in folder.glob("*-patches-list.json"):
        source = db.read_json(path)
        patch, = source["patches"]
        source["patches"] = [
            {**patch, "name": name, "compatiblePackages": value}
            for name, value in restrictions.items()
        ]
        write(path, source)
        proof = path.with_name(path.name.replace("-patches-list", "-extraction"))
        write(proof, {**db.read_json(proof), "patch_list_hash": db.digest(path.read_bytes())})

    def publish(releases):
        archive(tmp_path, releases)
        save_history(tmp_path, inventory, {SOURCE: releases, "https://gitlab.com/team/empty": []})
        db.build_database(tmp_path, restore=False)
        memory.publish(notification_output=tmp_path / "published.json")
        active = memory.active()
        document = memory.document(active)
        memory.verify_database(active["seq"], document)
        return {
            row["name"]: row["compatiblePackages"]
            for path, digest in cloud.document_files(document).items()
            if path.startswith("patches/")
            for row in json.loads(memory.verified_blob(digest))
        }

    assert publish(page) == restrictions
    verified = notify.read(tmp_path / "published.json")
    folder.rename(tmp_path / "unused")
    assert publish([]) == {}
    retired = memory.read_records(memory.document(memory.active()))
    patches = [entry["data"] for entry in retired if entry["kind"] == "patch"]
    assert len(patches) == len(restrictions)
    assert all(row["compatiblePackages"] == row["packages"] for row in patches)
    (tmp_path / "unused").rename(folder)
    for path in folder.glob("*-patches-list.json"):
        proof = path.with_name(path.name.replace("-patches-list", "-extraction"))
        write(proof, {**db.read_json(proof), "patch_list_hash": None, "status": "runtime_timeout"})
        path.unlink()
    assert publish(page) == restrictions
    restored = notify.read(tmp_path / "published.json")
    assert restored == verified
    assert notify.changes(restored, verified) == ([], [])


def test_rollback_rechecks_reused_tip_snapshot_objects(tmp_path, monkeypatch):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    memory.publish()
    first = memory.active()
    original = memory.document(first)
    metadata = {SOURCE: {"source_metadatum": {"repo_description": "New source metadata"}}}
    (tmp_path / "database/repository-metadata.json").write_text(json.dumps(metadata))
    db.build_database(tmp_path)
    memory.publish()
    tip = memory.active()
    digest = cloud.document_files(memory.document(tip))["sources.json"]
    assert digest not in memory.object_digests(original)
    memory.objects["objects/" + digest] = b"corrupt"
    memory.restore_generation(first, original, "RESTORE")

    # A different generation needs the same sources.json, but no tip-only release records.
    (tmp_path / "internal/cache/refresh-jobs.json").write_text(json.dumps([
        {"job_id": "job", "job_type": "BUNDLES", "status": "COMPLETED"},
    ]))
    db.build_database(tmp_path)
    memory.publish()
    active = memory.active()
    assert active["seq"] > tip["seq"]
    document = memory.document(active)
    assert cloud.document_files(document)["sources.json"] == digest
    memory.verify_document(document)
    memory.verify_database(active["seq"], document)


def damaged_tip_with_new_ids(tmp_path, monkeypatch):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    folder = fixture(tmp_path)
    folder.rename(tmp_path / "pending")
    archive(tmp_path, [release(1)])
    db.build_database(tmp_path)
    memory.publish()
    first = memory.active()
    (tmp_path / "pending").rename(folder)
    db.build_database(tmp_path, restore=False)
    memory.publish()
    tip = memory.active()
    memory.restore_generation(first, memory.document(first), "RESTORE")
    memory.sql(
        "UPDATE catalog_records SET data='{}' WHERE kind='bundle' AND from_seq=?", [tip["seq"]]
    )
    return memory, first, tip


def test_rollback_replays_damaged_tip_when_current_already_has_its_bundle(tmp_path, monkeypatch):
    memory, first, tip = damaged_tip_with_new_ids(tmp_path, monkeypatch)
    memory.publish()
    active = memory.active()
    assert active["generation"] == tip["generation"] and active["seq"] > tip["seq"]
    memory.verify_database(active["seq"], memory.document(active))
    memory.verify_database(first["seq"], memory.document(first))


@pytest.mark.parametrize("stop", ["demoted", "deleted"])
@pytest.mark.parametrize("refresh_inputs", [False, True])
def test_interrupted_tip_repair_reserves_ids_on_a_fresh_runner(
    tmp_path, monkeypatch, stop, refresh_inputs
):
    from test_generate_database import write

    memory, first, tip = damaged_tip_with_new_ids(tmp_path, monkeypatch)
    reserved = db.read_json(tmp_path / "database/ids.json")
    memory.checkpoint()
    sql = memory.sql

    def interrupt(statement, params=()):
        result = sql(statement, params)
        if params == [tip["seq"]] and statement.startswith({
            "demoted": "UPDATE catalog_generations SET status='staging'",
            "deleted": "DELETE FROM catalog_generations WHERE seq=",
        }[stop]):
            raise RuntimeError("interrupted repair")
        return result

    with monkeypatch.context() as scoped:
        scoped.setattr(memory, "sql", interrupt)
        with pytest.raises(RuntimeError, match="interrupted repair"):
            memory.publish()
    assert memory.active() == first
    memory.prune("PRUNE")

    # Only D1 and R2 survive. A different binary must not reuse either published ID.
    root = tmp_path / "fresh"
    monkeypatch.setattr(cloud, "ROOT", root)
    fresh = MemoryCloud(root)
    memory.database.backup(fresh.database)
    fresh.objects.update(memory.objects)
    folder = fixture(root)
    for proof in folder.glob("*-extraction.json"):
        write(proof, {**db.read_json(proof), "file_hash": "b" * 64})
    fresh.download_catalog(fresh.document(first), refresh_inputs=refresh_inputs)
    fresh.restore_checkpoint()
    db.build_database(root, restore=False)
    current = db.read_json(root / "database/ids.json")
    for table in ("bundle", "patch"):
        new_key, = current[table].keys() - reserved[table].keys()
        assert current[table][new_key] > max(reserved[table].values())
        assert reserved[table].items() <= current[table].items()
    fresh.verify_database(first["seq"], fresh.document(first))


def test_unpublished_staging_cannot_reserve_ids(tmp_path, monkeypatch):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    memory.publish()
    active = memory.document(memory.active())
    ids = tmp_path / "database/ids.json"
    published = db.read_json(ids)
    pending = db.read_json(ids)
    pending["bundle"]["unpublished"] = 999
    ids.write_bytes(db.encoded(pending))
    archive(tmp_path, [release(1, body="Unpublished")])
    memory.fail_insert = True
    with pytest.raises(RuntimeError, match="Interrupted import"):
        memory.publish()
    ids.unlink()
    memory.download_catalog(active, refresh_inputs=True)
    assert db.read_json(ids) == published


def test_tip_repair_checks_reservations_before_demotion(tmp_path, monkeypatch):
    memory, first, tip = damaged_tip_with_new_ids(tmp_path, monkeypatch)
    put = memory.put

    def lost_write(key, body):
        if key != first["manifest_key"]:
            put(key, body)

    monkeypatch.setattr(memory, "put", lost_write)
    with pytest.raises(ValueError, match="ID reservations"):
        memory.publish()
    assert memory.active() == first
    assert memory.sql("SELECT * FROM catalog_generations WHERE seq=?", [tip["seq"]]) == [tip]


def test_rollback_replaces_retained_patch_rows_when_release_disappears(tmp_path, monkeypatch):
    from test_generate_database import write

    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    folder = fixture(tmp_path)

    def publish():
        db.build_database(tmp_path, restore=False)
        memory.publish()
        active = memory.active()
        document = memory.document(active)
        memory.verify_database(active["seq"], document)
        rows = {(r["kind"], r["key"]): r["data"] for r in memory.read_records(document)}
        return active, document, rows

    def timeout():
        for proof in folder.glob("*-extraction.json"):
            write(proof, {
                **db.read_json(proof), "status": "runtime_timeout", "patch_list_hash": None,
            })

    def remove_lists():
        for path in folder.glob("*-patches-list.json"):
            path.unlink()

    archive(tmp_path, [release(1)])
    timeout()
    for path in folder.glob("*-patches-list.json"):
        data = db.read_json(path)
        old = {**data["patches"][0], "name": "Outdated", "compatiblePackages": {"com.old": ["1"]}}
        write(path, {**data, "patches": [old, {**old, "name": "Removed"}]})
    # A missing list can leave the previous unverified rows in historical storage.
    publish()
    remove_lists()
    first, original, stale = publish()
    bundle, = (key for kind, key in stale if kind == "bundle")
    assert stale["bundle", bundle]["metadata_status"] == "missing"
    assert sum(kind == "patch" for kind, _ in stale) == 2

    fixture(tmp_path)
    _, _, tip = publish()
    expected = {k: row for k, row in tip.items() if k[0] in {"patch", "patch_package"}}
    assert tip["bundle", bundle]["metadata_status"] == "verified"
    assert tip["bundle", bundle]["patch_count"] == 1
    memory.restore_generation(first, original, "RESTORE")
    memory.download_catalog(original, refresh_inputs=True)
    history = tmp_path / "internal/cache/history/releases.json"
    archive(tmp_path, [])
    write(history, {SOURCE: {}})
    _, _, retired = publish()
    assert retired["bundle", bundle]["availability"] == "unavailable"
    assert retired["bundle", bundle]["metadata_status"] == "verified"
    assert {k: v for k, v in retired.items() if k[0] in {"patch", "patch_package"}} == expected

    archive(tmp_path, [release(1)])
    write(history, {SOURCE: {"v1": False}})
    timeout()
    remove_lists()
    _, document, current = publish()
    assert {k: v for k, v in current.items() if k[0] in {"patch", "patch_package"}} == expected
    assert_recovered_indexes(memory, document, bundle, current)


def test_rollback_history_respects_active_and_current_inventories():
    current = {("history_release", "new"): {}, ("bundle", "new"): {}}
    active = {("history_release", "old"): {}, ("bundle", "old"): {}}
    missing = {"source_url": SOURCE, "bundle_ids": ["new", "old"]}
    tip = {
        ("history_release", "missing"): missing,
        ("history_release", "draft"): {"source_url": SOURCE, "draft": True},
        ("history_release", "future"): {"source_url": SOURCE, "upcoming_release": True},
        ("refresh_jobs", "job"): {},
        ("bundle", "unrelated"): {},
    }
    for key in ("new", "old"):
        tip["history_release", key] = {"source_url": SOURCE, "changelog": "rolled back"}
        tip["bundle", key] = {"patch_count": 1}
        tip["patch", key] = {"bundle_id": key}
    assert cloud.rollback_history(current, active, tip, {SOURCE}) == {
        ("history_release", "missing"): missing
    }


@pytest.mark.parametrize("damage", ["r2", "d1"])
def test_rollback_rejects_damaged_tip_only_history(tmp_path, monkeypatch, damage):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    memory.publish()
    first = memory.active()
    history = tmp_path / "internal/cache/history/archive.json"
    original = history.read_bytes()
    archive(tmp_path, [release(1), release(2)])
    memory.publish()
    tip = memory.active()
    memory.restore_generation(first, memory.document(first), "RESTORE")
    history.write_bytes(original)
    archive(tmp_path, [release(3)])
    if damage == "r2":
        digest = memory.document(tip)["record_blocks"][0]
        memory.objects["objects/" + digest] = b"corrupt"
        error = "integrity"
    else:
        memory.sql(
            "UPDATE catalog_records SET data='{}' WHERE kind='history_release' AND from_seq=?",
            [tip["seq"]],
        )
        error = "D1 generation body"
    with pytest.raises(ValueError, match=error):
        memory.publish()
    assert memory.active() == first
    assert not memory.sql("SELECT seq FROM catalog_generations WHERE status='staging'")


@pytest.mark.parametrize("source_state,release_state", [
    ("enabled", "missing"), ("disabled", "missing"), ("removed", "missing"),
    ("enabled", "restored"), ("enabled", "rediscovered"), ("enabled", "renamed"),
])
def test_rollback_retains_only_configured_historical_bundles(
    tmp_path, monkeypatch, source_state, release_state
):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    folder = fixture(tmp_path)
    # Only the second generation has a bundle, its patches, and package links.
    folder.rename(tmp_path / "pending")
    archive(tmp_path, [release(1, body="Restored")] if release_state == "restored" else [])
    db.build_database(tmp_path)
    memory.publish()
    first = memory.active()
    original = memory.document(first)
    (tmp_path / "pending").rename(folder)
    archive(tmp_path, [release(1)])
    app = {"app_name": "Example", "icon_url": "https://example.test/icon.png",
           "metadata_source": "fdroid"}
    (tmp_path / "database/app-metadata.json").write_text(json.dumps({"apps": {"com.video": app}}))
    db.build_database(tmp_path, restore=False)
    memory.publish()
    tip_records = memory.read_records(memory.document(memory.active()))
    kinds = {"history_release", "bundle", "patch", "patch_package", "package", "app"}
    expected = {(row["kind"], row["key"]) for row in tip_records if row["kind"] in kinds}
    assert {kind for kind, _ in expected} == kinds

    memory.restore_generation(first, original, "RESTORE")
    memory.download_catalog(original, refresh_inputs=True)
    folder.rename(tmp_path / "unused")
    config = tmp_path / "config/sources.json"
    inventory = json.loads(config.read_bytes())
    for key in ("demo-latest", "demo-stable"):
        if source_state == "removed":
            del inventory[key]
        elif source_state == "disabled":
            inventory[key]["disabled"] = True
    config.write_text(json.dumps(inventory))
    current = []
    if release_state in {"rediscovered", "renamed"}:
        tag = "v2" if release_state == "renamed" else "v1"
        current = [release(1, tag_name=tag, body="Fresh")]
    archive(tmp_path, current)
    db.build_database(tmp_path)
    memory.publish()
    active = memory.active()
    document = memory.document(active)
    memory.verify_database(active["seq"], document)
    rows = {(row["kind"], row["key"]): row["data"] for row in memory.read_records(document)}
    if source_state == "removed":
        assert expected.isdisjoint(rows)
        assert len(memory.sql("SELECT * FROM catalog_generations")) == 1
    else:
        assert expected <= rows.keys()
        bundle, = (row for (kind, _), row in rows.items() if kind == "bundle")
        assert bundle["availability"] == "unavailable" and not bundle["is_latest"]
        retained, = (row for (kind, _), row in rows.items() if kind == "history_release")
        if release_state == "renamed":
            assert retained["bundle_ids"] == retained["runtimes"] == retained["bundle_types"] == []
        else:
            assert retained["bundle_ids"] == [bundle["catalog_id"]]
        if current or release_state == "restored":
            assert retained["changelog"] == ("Fresh" if current else "Restored")
        assert {key: rows["app", "com.video"][key] for key in app} == app
        source = rows["source", bundle["source_id"]]
        assert source["enabled"] == (source_state == "enabled") and not source["bundles"]


@pytest.mark.parametrize("initial_id, current_id, initial_tag, current_tag, restored_tag", [
    (1, None, "v1", "v1", False), (None, 1, "v1", "v1", False), (1, 2, "v1", "v1", False),
    (None, 12, "12", "v2", False), (12, None, "v2", "12", False), (1, 1, "v1", "v1.1", False),
    (1, None, "v1", "v1", True), (1, 2, "v1", "v1", True), (1, 1, "v1", "v2", True),
    (1, 1, "v2", "v1", True),
])
def test_rollback_reconciles_rediscovery(
    tmp_path, monkeypatch, initial_id, current_id, initial_tag, current_tag, restored_tag
):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    fixture(tmp_path)
    archive(tmp_path, [release(1, id=None, body="Restored")] if restored_tag else [])
    db.build_database(tmp_path)
    memory.publish()
    first = memory.active()
    initial = release(1, id=initial_id, tag_name=initial_tag)
    prior = archive(tmp_path, [initial])["releases"]
    tip, = (r for r in prior.values() if r["tag"] == initial_tag)
    memory.publish()
    original = memory.document(first)
    memory.restore_generation(first, original, "RESTORE")
    memory.download_catalog(original, refresh_inputs=True)
    fresh = release(1, id=current_id, tag_name=current_tag, body="Fresh")
    archive(tmp_path, [fresh])
    db.build_database(tmp_path, restore=False)
    memory.publish()
    active = memory.active()
    document = memory.document(active)
    memory.verify_database(active["seq"], document)
    published = json.loads(memory.refresh_entries(document)["internal/cache/history/archive.json"])
    releases = published["releases"]
    # A post-publish checkpoint can still use the ID assigned before reconciliation.
    archive(tmp_path, [{**fresh, "body": "Pending"}])
    memory.checkpoint()
    memory.download_catalog(document, refresh_inputs=True)
    memory.restore_checkpoint()
    archive_path = tmp_path / "internal/cache/history/archive.json"
    resumed = json.loads(archive_path.read_bytes())["releases"]
    for rows, description in ((releases, "Fresh"), (resumed, "Pending")):
        if restored_tag and initial_tag == "v2":
            # The numbered release takes over a retired tag from the restored snapshot.
            assert rows.keys() == prior.keys()
            current = rows[tip["id"]]
            assert current["upstream_id"] == "1"
            assert current["first_seen_at"] == tip["first_seen_at"]
            old, = (row for key, row in rows.items() if key != tip["id"])
            assert old["upstream_id"] is None and old["availability"] == "unavailable"
        elif current_id == 2 or "12" in (initial_tag, current_tag):
            assert len(rows) == 2 and rows[tip["id"]]["availability"] == "unavailable"
            assert rows[tip["id"]]["tag"] == initial_tag
            current, = (row for key, row in rows.items() if key != tip["id"])
            if restored_tag:
                assert rows[tip["id"]]["upstream_id"] == "1"
                assert rows[tip["id"]]["changelog"] == "Restored"
                assert current["first_seen_at"] == releases[current["id"]]["last_verified_at"]
            assert current["upstream_id"] == (str(current_id) if current_id else None)
        else:
            assert set(rows) == {tip["id"]}
            current = rows[tip["id"]]
            assert current["id"] == tip["id"] and current["upstream_id"] == "1"
            assert current["first_seen_at"] == tip["first_seen_at"]
        assert current["tag"] == current_tag and rows[current["id"]] == current
        assert current["availability"] == "available" and current["changelog"] == description
    if restored_tag:
        db.build_database(tmp_path)
        memory.publish()
        entries = memory.refresh_entries(memory.document(memory.active()))
        assert json.loads(entries["internal/cache/history/archive.json"])["releases"] == resumed


@pytest.mark.parametrize(("provider", "local", "status"), [
    (None, None, "artifact_download_timeout"),
    ("revision", None, "artifact_download_timeout"),
    ("b" * 64, None, "artifact_download_timeout"),
    ("a" * 64, "b" * 64, "runtime_timeout"),
    ("a" * 64, None, "artifact_digest_mismatch"),
])
def test_recovery_requires_uncontradicted_binary_identity(provider, local, status):
    verified = {"file_hash": "a" * 64, "metadata_status": "verified"}
    observed = {
        "metadata_status": "missing", "file_hash": local,
        "provider_digest": provider, "extraction_status": status,
    }
    assert not cloud.can_recover_inventory(verified, observed)


def test_recovery_across_ids_requires_a_unique_matching_asset_and_empty_alias():
    asset = {
        "source_id": "source", "version": "v1", "is_prerelease": False,
        "bundle_type": "ReVanced:v22", "download_url": "https://test/patch.rvp",
    }
    verified = {**asset, "file_hash": "a" * 64, "metadata_status": "verified"}
    observed = {
        **asset, "provider_digest": "sha256:" + "A" * 64, "metadata_status": "missing",
        "extraction_status": "artifact_download_timeout",
    }
    current = {("bundle", "alias"): observed}
    previous = {("bundle", "verified"): verified}
    assert cloud.missing_bundle_aliases(current, previous) == {"alias": "verified"}
    for change in (
        {"source_id": "other"}, {"version": "v2"}, {"is_prerelease": True},
        {"bundle_type": "Reseam"}, {"download_url": "https://test/other.rvp"},
        {"provider_digest": "b" * 64}, {"provider_digest": "opaque"},
        {"extraction_status": "artifact_digest_mismatch"}, {"patch_list_available": True},
    ):
        changed = {("bundle", "alias"): {**observed, **change}}
        assert not cloud.missing_bundle_aliases(changed, previous), change
    for conflict in (
        {("bundle", "other"): verified}, {("bundle", "alias"): verified},
        {("patch", "retained"): {"bundle_id": "alias"}},
    ):
        assert not cloud.missing_bundle_aliases(current, {**previous, **conflict})
    assert not cloud.missing_bundle_aliases({**current, **previous}, previous)


def test_verified_rediscovery_requires_a_unique_published_owner():
    asset = {
        "source_id": "source", "version": "v1", "is_prerelease": False,
        "bundle_type": "ReVanced:v22", "download_url": "https://test/patch.rvp",
        "metadata_status": "verified", "file_hash": "a" * 64, "patch_list_available": True,
    }
    current = {("bundle", "alias"): {**asset, "file_hash": "A" * 64}}
    previous = {("bundle", "published"): asset}
    assert cloud.missing_bundle_aliases(current, previous) == {"alias": "published"}
    for change in (
        {"file_hash": None, "provider_digest": "a" * 64}, {"file_hash": "b" * 64},
        {"extraction_status": "artifact_digest_mismatch"}, {"provider_digest": "b" * 64},
        {"provider_digest": "new", "extracted_provider_digest": "old"},
        {"metadata_status": "unverified"}, {"patch_list_available": False},
        {"is_prerelease": True}, {"download_url": "https://test/other.rvp"},
    ):
        candidate = {("bundle", "alias"): {**asset, **change}}
        assert not cloud.missing_bundle_aliases(candidate, previous), change
    for conflict in (
        {("bundle", "other"): asset}, {("bundle", "alias"): {**asset, "file_hash": "b" * 64}},
        {("patch", "protected"): {"bundle_id": "alias"}},
    ):
        assert not cloud.missing_bundle_aliases(current, {**previous, **conflict})


@pytest.mark.parametrize("owner, number", [("unrelated", 1), ("published", 3)])
def test_verified_rediscovery_rejects_conflicting_patch_ids(tmp_path, monkeypatch, owner, number):
    from test_generate_database import write

    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    registry = {
        "bundle": {"published": 1, "alias": 2},
        "patch": {"published:0": 1, "alias:0": 2, "unrelated:0": 3},
    }
    path = tmp_path / "database/ids.json"
    write(path, registry)
    current = {
        ("bundle", "published"): {"id": 1},
        ("patch", "alias:0"): {"bundle_id": "alias", "id": 2},
    }
    prior = {("patch", "published:0"): {"bundle_id": owner, "id": number}}
    with pytest.raises(ValueError, match="Conflicting recovered patch identities"):
        cloud.rekey_rediscovered_patches(current, prior, {"alias": "published"})
    assert db.read_json(path) == registry


@pytest.mark.parametrize("scenario", ["same", "repair", "shorter", "replacement"])
def test_verified_rediscovery_after_rollback(tmp_path, monkeypatch, scenario):
    from test_generate_database import write

    from scripts import notify_catalog_update as notify

    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    folder = fixture(tmp_path, verified=False)
    for path in folder.glob("*-patches-list.json"):
        path.unlink()
    folder.rename(tmp_path / "pending")
    archive(tmp_path, [])
    db.build_database(tmp_path, restore=False)
    memory.publish()
    first = memory.active()
    original = memory.document(first)

    # The ID published before the first download survives the first successful extraction.
    (tmp_path / "pending").rename(folder)
    upstream = release(1, prerelease=False)
    upstream["assets"][0].update(
        name="demo.rvp", browser_download_url="https://example.test/demo.rvp"
    )
    archive(tmp_path, [upstream])
    db.build_database(tmp_path, restore=False)
    memory.publish()
    missing, = (item for item in memory.read_records(memory.document(memory.active()))
                if item["kind"] == "bundle")
    assert missing["data"]["file_hash"] is None
    bundle = missing["key"]
    fixture(tmp_path)
    if scenario == "shorter":
        for path in folder.glob("*-patches-list.json"):
            data = db.read_json(path)
            data["patches"].append({"name": "Removed", "compatiblePackages": {"com.old": None}})
            write(path, data)
            proof = path.with_name(path.name.replace("-patches-list", "-extraction"))
            write(proof, {**db.read_json(proof), "patch_list_hash": db.digest(path.read_bytes())})
    db.build_database(tmp_path, restore=False)
    memory.publish()
    tip, _ = memory.publication_records(memory.document(memory.active()))
    assert tip["bundle", bundle]["metadata_status"] == "verified"
    patch = bundle + ":0"
    previous = notify.capture(tmp_path)

    memory.restore_generation(first, original, "RESTORE")
    memory.download_catalog(original, refresh_inputs=True)
    archive(tmp_path, [{**upstream, "body": "Fresh notes"}])
    if scenario == "shorter":
        fixture(tmp_path)
    for raw in folder.glob("*-patches-bundle.json"):
        write(raw, {**db.read_json(raw), "description": "Fresh description"})
        proof = raw.with_name(raw.name.replace("-patches-bundle", "-extraction"))
        if scenario == "repair":
            path = raw.with_name(raw.name.replace("-patches-bundle", "-patches-list"))
            data = db.read_json(path)
            data["patches"][0].update(
                description="Edited", compatiblePackages={"com.video": ["2.0"]}
            )
            data["patches"].extend([
                {"name": "Helper", "hidden": True},
                {"name": "Added", "compatiblePackages": {"com.added": None}},
            ])
            write(path, data)
            write(proof, {**db.read_json(proof), "patch_list_hash": db.digest(path.read_bytes())})
        elif scenario == "replacement":
            write(proof, {**db.read_json(proof), "file_hash": "b" * 64})
    db.build_database(tmp_path, restore=False)
    _, current = cloud.catalog_records(tmp_path)
    alias, = (key for kind, key in current if kind == "bundle")
    assert alias != bundle and current["bundle", alias]["metadata_status"] == "verified"
    reserved = db.read_json(tmp_path / "database/ids.json")
    expected = notify.capture(tmp_path)
    changed = scenario in {"repair", "shorter"}
    assert bool(notify.changes(previous, expected)[0]) == changed
    published = tmp_path / "published.json"
    memory.publish(notification_output=published)
    active = memory.active()
    document = memory.document(active)
    memory.verify_database(active["seq"], document)
    rows, _ = memory.publication_records(document)
    if scenario == "replacement":
        assert rows["bundle", bundle]["availability"] == "unavailable"
        assert rows["patch", patch] == tip["patch", patch]
        assert rows["patch", alias + ":0"] == current["patch", alias + ":0"]
        return

    assert {key for kind, key in rows if kind == "bundle"} == {bundle}
    assert rows["bundle", bundle]["id"] == missing["data"]["id"]
    assert rows["bundle", bundle]["description"] == "Fresh description"
    assert rows["patch", patch]["id"] == tip["patch", patch]["id"]
    release_row, = (row for (kind, _), row in rows.items() if kind == "history_release")
    assert release_row["bundle_ids"] == [bundle] and release_row["changelog"] == "Fresh notes"
    assert document["patch_indexes_aligned"] is True and notify.read(published) == expected
    files = cloud.document_files(document)

    def read(name):
        return json.loads(memory.verified_blob(files[name]))

    registry = json.loads(memory.verified_blob(document["ids"]))
    for table, mapping in reserved.items():
        assert mapping.items() <= registry[table].items()
    ids = read("ids.json")
    assert ids["bundle"] == {bundle: missing["data"]["id"]}
    private = read("history.json")[bundle]["bundle"]
    assert private["id"] == bundle and private["patch_list_available"] is True
    source = next(row for row in read("sources.json") if row["id"] == private["source_id"])
    assert source["bundles"] == rows["source", source["id"]]["bundles"] == [bundle]
    assert read(f"bundles/{bundle}.json")["legacy_id"] == missing["data"]["id"]
    by_bundle = read("patch-bundle-index.json")
    assert by_bundle.keys() == {bundle}
    page, = by_bundle[bundle]
    public = {row["id"]: row for row in read(page)}
    assert {key: row["legacy_id"] for key, row in public.items()} == ids["patch"]
    assert all(row["bundle_id"] == bundle for row in public.values())
    assert read("patch-index.json")["patch_ids"] == {
        str(number): [page] for number in ids["patch"].values()
    }
    assert ("app", "com.old") not in rows
    assert {app["package_name"]: app for app in read("apps.json")} == {
        key: row for (kind, key), row in rows.items() if kind == "app"
    }
    assert read("app-bundles.json")[0]["id"] == bundle
    assert read("graphql-bundles.json")["rows"][0][:2] == [bundle, missing["data"]["id"]]
    if scenario == "repair":
        assert rows["patch", patch]["description"] == "Edited"
        assert public[patch]["compatiblePackages"] == {"com.video": ["2.0"]}
        assert set(ids["patch"]) == {patch, bundle + ":2"}
        assert ids["patch"][bundle + ":2"] > max(reserved["patch"].values())
        assert read("patch-name-ids.json")["Added"] == [ids["patch"][bundle + ":2"]]
        assert rows["app", "com.video"]["versions"] == ["2.0"]
    else:
        assert ids["patch"] == {patch: tip["patch", patch]["id"]}
    links = {key: row for (kind, key), row in rows.items() if kind == "patch_package"}
    assert len(links) == 2
    for key, link in links.items():
        assert rows["patch", link["patch_id"]]["bundle_fk"] == missing["data"]["id"]
        assert link["patch_fk"] == ids["patch"][link["patch_id"]]
        assert key == f"{link['patch_fk']}:{link['package_fk']}"
    memory.download_catalog(document, refresh_inputs=True)
    assert notify.capture(tmp_path) == expected
    db.build_database(tmp_path, restore=False)
    memory.publish()
    replay = memory.document(memory.active())
    again, _ = memory.publication_records(replay)
    assert replay["patch_indexes_aligned"] is True
    assert cloud.public_patch_rows(again) == cloud.public_patch_rows(rows)
    assert ("bundle", alias) not in again and again["bundle", bundle] == rows["bundle", bundle]


def assert_recovered_indexes(memory, document, bundle, records):
    assert document["patch_indexes_aligned"] is True
    files = cloud.document_files(document)

    def read(name):
        return json.loads(memory.verified_blob(files[name]))

    summary, = read("bundles.json")
    detail = read(f"bundles/{bundle}.json")
    assert summary == {**detail, "detail_file": f"bundles/{bundle}.json"}
    assert detail["metadata_status"] == "verified" and detail["patch_count"] == 1
    assert not detail["need_patches_update"]
    assert not records["bundle", bundle]["need_patches_update"]
    assert read("app-bundles.json")[0]["packages"] == ["com.video"]
    app, = read("apps.json")
    assert app == records["app", "com.video"]
    link, = read(f"bundle-apps/{bundle}.json")
    assert link == {
        **{key: app[key] for key in ("package_name", "app_name", "metadata_source", "icon_url")},
        **app["bundles"][0],
    }
    assert link["versions"] == ["1.0", "2.0"] and link["patch_count"] == 1
    assert read("packages.json")[0]["versions"] == link["versions"]
    page, = read("patch-bundle-index.json")[bundle]
    patch, = read(page)
    assert patch["compatiblePackages"] == {"com.video": link["versions"]}
    assert read("patch-name-ids.json")["Hide ads"] == [patch["legacy_id"]]
    assert read("patch-statistics.json")["count"] == document["manifest"]["counts"]["patches"] == 1
    assert read("patch-package-counts.json")["com.video"] == {page: 1}
    assert {item["id"] for item in read("package-records.json")} == {
        row["package_fk"] for (kind, _), row in records.items() if kind == "patch_package"
    }
    # A recovered public list is not a new, locally checksummed extraction.
    private = read("history.json")[bundle]["bundle"]
    assert private["patch_list_available"] is False
    assert private["id"] == summary["id"] == bundle
    assert private["legacy_id"] == summary["legacy_id"] == records["bundle", bundle]["id"]
    assert read("ids.json")["bundle"] == {bundle: summary["legacy_id"]}
    source = next(row for row in read("sources.json") if row["id"] == summary["source_id"])
    assert source["bundles"] == records["source", source["id"]]["bundles"] == [bundle]
    release, = (row for (kind, _), row in records.items() if kind == "history_release")
    assert release["bundle_ids"] == [bundle]


def test_recovered_legacy_options_respect_terminal_failure(tmp_path, monkeypatch):
    from test_generate_database import terminal_fixture, write

    from scripts import extraction_policy

    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    memory = MemoryCloud(tmp_path)
    folder = fixture(tmp_path)
    folder.rename(tmp_path / "pending")
    archive(tmp_path, [])
    db.build_database(tmp_path)
    memory.publish()
    first = memory.active()
    original = memory.document(first)

    (tmp_path / "pending").rename(folder)
    archive(tmp_path, [release(1)])
    for path in folder.glob("*-patches-list.json"):
        data = db.read_json(path)
        data["patches"][0]["options"] = [{"type": "kotlin.IntArray", "default": "[I@77de23e"}]
        write(path, data)
        proof = path.with_name(path.name.replace("-patches-list", "-extraction"))
        write(proof, {**db.read_json(proof), "completeness_version": 4,
                      "patch_list_hash": db.digest(path.read_bytes())})
    # Publish under the old completeness rules, before stringified arrays required repair.
    with monkeypatch.context() as legacy:
        legacy.setattr(extraction_policy, "_legacy_option_metadata", lambda *_: False)
        db.build_database(tmp_path, restore=False)
        memory.publish()
    tip, _ = memory.publication_records(memory.document(memory.active()))
    bundle, = (key for kind, key in tip if kind == "bundle")
    assert tip["bundle", bundle]["metadata_status"] == "verified"

    memory.restore_generation(first, original, "RESTORE")
    memory.download_catalog(original, refresh_inputs=True)
    for path in terminal_fixture(tmp_path).glob("*-patches-list.json"):
        path.unlink()
    archive(tmp_path, [release(1)])
    db.build_database(tmp_path, restore=False)
    memory.publish()
    active = memory.active()
    document = memory.document(active)
    memory.verify_database(active["seq"], document)
    records, _ = memory.publication_records(document)
    files = cloud.document_files(document)
    summary, = json.loads(memory.verified_blob(files["bundles.json"]))
    for row in (summary, records["bundle", bundle]):
        assert row["metadata_status"] == "unverified" and row["patch_list_available"]
        assert row["extraction_terminal"] and not row["need_patches_update"]


def test_recovery_does_not_announce_unchanged_keyed_options(tmp_path, monkeypatch):
    from test_generate_database import write

    from scripts import notify_catalog_update as notify

    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    memory = MemoryCloud(tmp_path)
    folder = fixture(tmp_path)
    archive(tmp_path, [release(1)])
    published = tmp_path / "published.json"

    def publish(default):
        for proof in folder.glob("*-extraction.json"):
            path = proof.with_name(proof.name.replace("-extraction", "-patches-list"))
            status = db.read_json(proof)
            if default is None:
                path.unlink()
                status.update(status="runtime_timeout", patch_list_hash=None)
            else:
                write(path, {
                    "version": "v1", "metadata_schema_version": db.PATCH_METADATA_SCHEMA_VERSION,
                    "patches": [{"name": "Patch", "options": {"color": {"default": default}}}],
                })
                status.update(status="verified", patch_list_hash=db.digest(path.read_bytes()))
            write(proof, status)
        db.build_database(tmp_path, restore=False)
        memory.publish(notification_output=published)
        return notify.read(published)

    verified = publish("blue")
    recovered = publish(None)
    assert verified and recovered == verified
    assert notify.changes(verified, recovered) == ([], [])
    restored = publish("blue")
    assert notify.changes(recovered, restored) == ([], [])
    updated, added = notify.changes(restored, publish("red"))
    assert len(updated) == 1 and "patches updated" in updated[0] and not added


@pytest.mark.parametrize("damage", ["edited", "missing"])
def test_inventory_recovery_rejects_damaged_bundle_detail(tmp_path, monkeypatch, damage):
    from test_generate_database import write

    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    folder = fixture(tmp_path)
    archive(tmp_path, [release(1)])
    db.build_database(tmp_path)
    memory.publish()
    original = memory.active()
    for path in folder.glob("*-patches-list.json"):
        proof = path.with_name(path.name.replace("-patches-list", "-extraction"))
        write(proof, {**db.read_json(proof), "status": "runtime_timeout", "patch_list_hash": None})
        path.unlink()
    manifest = db.build_database(tmp_path, restore=False)
    base = tmp_path / "database" / manifest["snapshot"]
    detail, = (base / "bundles").glob("*.json")
    assert db.read_json(detail)["metadata_status"] == "missing"
    if damage == "edited":
        write(detail, {**db.read_json(detail), "description": "Unchecked detail"})
    else:
        detail.unlink()
    with pytest.raises(ValueError, match="integrity mismatch"):
        memory.publish()
    assert memory.active() == original


def test_recovered_keyed_options_match_public_snapshot(tmp_path, monkeypatch):
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    manifest, records = cloud.catalog_records(tmp_path)
    base = tmp_path / "database" / manifest["snapshot"]
    patch, = (key for kind, key in records if kind == "patch")
    prior = records["patch", patch]
    prior["options"] = {"color": {"default": "blue", "values": {"Red": "red"}}}
    scratch = tmp_path / "recovered"
    scratch.mkdir()
    rebuilt = MemoryCloud(tmp_path).recovered_snapshot(
        base, manifest, records, {prior["bundle_id"]}, {}, {}, {}, scratch,
    )
    row, = db.read_json(scratch / rebuilt["snapshot"] / "patches/00000.json")
    assert row["options"] == [{"key": "color", "default": "blue", "values": {"Red": "red"}}]
    assert records["patch", patch]["options"] == row["options"]
    assert records["patch", patch]["id"] == prior["id"] == row["legacy_id"]
    assert "key" not in prior["options"]["color"]


@pytest.mark.parametrize("mixed", [True, False])
def test_recovered_legacy_summary_excludes_helpers(tmp_path, monkeypatch, mixed):
    from test_generate_database import write

    from scripts import source_cleanup

    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    folder = fixture(tmp_path)
    archive(tmp_path, [release(1)])
    helper = {"name": "Helper", "hidden": True, "compatiblePackages": {"com.helper.only": None}}
    for path in folder.glob("*-patches-list.json"):
        data = db.read_json(path)
        data["patches"] = [helper, *data["patches"]] if mixed else [helper]
        write(path, data)
        proof = path.with_name(path.name.replace("-patches-list", "-extraction"))
        write(proof, {**db.read_json(proof), "patch_list_hash": db.digest(path.read_bytes())})
    # Seed an older generation whose public inventory included hidden dependencies.
    with monkeypatch.context() as legacy:
        legacy.setattr(db, "is_internal_patch", lambda patch, family=None: False)
        legacy.setattr(source_cleanup, "is_internal_patch", lambda patch, family=None: False)
        db.build_database(tmp_path)
        memory.publish()
    original = memory.document(memory.active())
    previous, _ = memory.publication_records(original)
    bundle, = (key for kind, key in previous if kind == "bundle")
    assert previous["patch", bundle + ":0"]["hidden"]
    assert previous["bundle", bundle]["patch_count"] == 1 + int(mixed)
    for path in folder.glob("*-patches-list.json"):
        proof = path.with_name(path.name.replace("-patches-list", "-extraction"))
        write(proof, {**db.read_json(proof), "status": "runtime_timeout", "patch_list_hash": None})
        path.unlink()
    write(tmp_path / "config/apps.json", {"com.video": {"app_name": "Video"}})
    db.build_database(tmp_path, restore=False)
    memory.publish()
    active = memory.active()
    document = memory.document(active)
    memory.verify_database(active["seq"], document)
    records, _ = memory.publication_records(document)
    files = cloud.document_files(document)

    def read(name):
        return json.loads(memory.verified_blob(files[name]))

    expected = ["com.video"] if mixed else []
    for row in (records["bundle", bundle], read("bundles.json")[0],
                read(f"bundles/{bundle}.json"), read("app-bundles.json")[0]):
        assert row["patch_count"] == int(mixed) and row["packages"] == expected
    assert records["bundle", bundle]["extracted_patch_count"] == 1 + int(mixed)
    assert records["bundle", bundle]["metadata_status"] == "verified"
    assert document["patch_indexes_aligned"] is True
    assert document["manifest"]["counts"]["patches"] == int(mixed)
    assert ("patch", bundle + ":0") not in records
    assert ("app", "com.helper.only") not in records
    assert not read("history.json")[bundle]["bundle"]["patch_list_available"]
    assert json.loads(memory.verified_blob(document["ids"]))["patch"][bundle + ":0"] == (
        previous["patch", bundle + ":0"]["id"]
    )
    if mixed:
        assert records["patch", bundle + ":1"]["id"] == previous["patch", bundle + ":1"]["id"]
        assert records["app", "com.video"]["app_name"] == "Video"
        assert_recovered_indexes(memory, document, bundle, records)


@pytest.mark.parametrize("scenario", [
    "retired", "timeout", "restored_missing", "replacement", "verified_empty",
    "replaced_missing", "replaced_verified", "download_timeout", "rediscovered_timeout",
])
def test_rollback_recovers_only_missing_inventories(tmp_path, monkeypatch, scenario):
    from test_generate_database import write

    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    folder = fixture(tmp_path)
    for raw in folder.glob("*-patches-bundle.json"):
        write(raw, {**db.read_json(raw), "provider_digest": "sha256:" + "a" * 64})
    replaced = scenario in {"replaced_missing", "replaced_verified"}
    if scenario == "replaced_verified":
        for patches in folder.glob("*-patches-list.json"):
            data = db.read_json(patches)
            data["patches"][0]["compatiblePackages"] = {"com.old": ["1"]}
            data["patches"].append({**data["patches"][0], "name": "Removed"})
            write(patches, data)
            proof = folder / patches.name.replace("-patches-list", "-extraction")
            write(proof, {
                **db.read_json(proof), "patch_list_hash": db.digest(patches.read_bytes()),
            })
    elif scenario in {"restored_missing", "replaced_missing", "download_timeout"}:
        for patches in folder.glob("*-patches-list.json"):
            patches.rename(tmp_path / patches.name)
        for proof in folder.glob("*-extraction.json"):
            write(proof, {
                **db.read_json(proof), "status": "runtime_timeout", "patch_list_hash": None,
                **({"status": "artifact_download_timeout", "file_hash": None}
                   if scenario == "download_timeout" else {}),
            })
    else:
        folder.rename(tmp_path / "pending")
    archive(tmp_path, [])
    db.build_database(tmp_path)
    memory.publish()
    first = memory.active()
    original = memory.document(first)
    if replaced:
        # The same public bundle ID now points to a different verified binary.
        folder = fixture(tmp_path)
        for raw in folder.glob("*-patches-bundle.json"):
            proof = folder / raw.name.replace("-patches-bundle", "-extraction")
            digest = "sha256:" + "b" * 64
            write(raw, {**db.read_json(raw), "provider_digest": digest})
            write(proof, {**db.read_json(proof), "file_hash": "b" * 64, "provider_digest": digest})
    elif scenario in {"restored_missing", "download_timeout"}:
        missing, = (r["data"] for r in memory.read_records(original) if r["kind"] == "bundle")
        assert missing["metadata_status"] == "missing"
        assert missing["file_hash"] == (None if scenario == "download_timeout" else "a" * 64)
        for patches in tmp_path.glob("*-patches-list.json"):
            patches.rename(folder / patches.name)
            proof = folder / patches.name.replace("-patches-list", "-extraction")
            write(proof, {**db.read_json(proof), "status": "verified", "file_hash": "a" * 64,
                          "patch_list_hash": db.digest((folder / patches.name).read_bytes())})
    else:
        (tmp_path / "pending").rename(folder)
    archive(tmp_path, [release(1)])
    db.build_database(tmp_path, restore=False)
    memory.publish()
    if scenario == "retired":
        # The old bundle survives a tag rename but no longer has an incoming release link.
        folder.rename(tmp_path / "unused")
        archive(tmp_path, [release(1, tag_name="v2")])
        db.build_database(tmp_path, restore=False)
        memory.publish()
    if scenario == "rediscovered_timeout":
        from scripts import notify_catalog_update as notify

        verified_capture = notify.capture(tmp_path)
    tip = memory.read_records(memory.document(memory.active()))
    inventory = {(r["kind"], r["key"]) for r in tip
                 if r["kind"] in {"patch", "patch_package", "package", "app"}}
    assert {kind for kind, _ in inventory} == {"patch", "patch_package", "package", "app"}
    bundle, = (r["key"] for r in tip if r["kind"] == "bundle")
    if replaced:
        old, = (r for r in memory.read_records(original) if r["kind"] == "bundle")
        assert old["key"] == bundle and old["data"]["file_hash"] == "a" * 64
        assert old["data"]["patch_count"] == (2 if scenario == "replaced_verified" else 0)
    memory.restore_generation(first, original, "RESTORE")
    memory.download_catalog(original, refresh_inputs=True)
    if scenario == "retired":
        assert not next(r["data"] for r in tip if r["kind"] == "history_release")["bundle_ids"]
        archive(tmp_path, [release(1, tag_name="v2", body="Fresh")])
    else:
        archive(tmp_path, [release(1)])
        for raw in folder.glob("*-patches-bundle.json"):
            proof = raw.with_name(raw.name.replace("-patches-bundle", "-extraction"))
            patches = raw.with_name(raw.name.replace("-patches-bundle", "-patches-list"))
            if scenario == "verified_empty":
                write(patches, {**db.read_json(patches), "patches": []})
                write(proof, {**db.read_json(proof), "completeness_version": 5,
                              "patch_list_hash": db.digest(patches.read_bytes())})
            else:
                checksum = ("b" if replaced or scenario == "replacement" else "a") * 64
                digest = "sha256:" + checksum
                download = scenario in {"download_timeout", "rediscovered_timeout"}
                write(raw, {**db.read_json(raw), "provider_digest": digest})
                write(proof, {
                    **db.read_json(proof), "patch_list_hash": None, "provider_digest": digest,
                    "status": "artifact_download_timeout" if download else "runtime_timeout",
                    "file_hash": None if download else checksum,
                })
                patches.unlink()
    db.build_database(tmp_path, restore=False)
    if scenario == "rediscovered_timeout":
        # The rollback predates this release. Without the downloaded hash the fresh
        # generator assigns a different catalog ID and reserves another numeric ID.
        _, before = cloud.catalog_records(tmp_path)
        alias, = (key for kind, key in before if kind == "bundle")
        assert alias != bundle
        reserved = db.read_json(tmp_path / "database/ids.json")["bundle"]
        assert reserved[alias] != reserved[bundle]
    published = tmp_path / "catalog-published.json"
    memory.publish(notification_output=published)
    if scenario == "rediscovered_timeout":
        assert notify.read(published) == verified_capture
        assert notify.capture(tmp_path) != verified_capture  # The local attempt still failed.
    active = memory.active()
    document = memory.document(active)
    memory.verify_database(active["seq"], document)
    rows = {(r["kind"], r["key"]): r["data"] for r in memory.read_records(document)}
    if replaced or scenario in {
        "retired", "timeout", "restored_missing", "download_timeout", "rediscovered_timeout",
    }:
        assert ("bundle", bundle) in rows and inventory <= rows.keys()
        if replaced:
            assert rows["bundle", bundle]["file_hash"] == "b" * 64
            kinds = {"patch", "patch_package", "package", "app"}
            assert {k for k in rows if k[0] in kinds} == inventory
        if scenario == "retired":
            assert rows["bundle", bundle]["availability"] == "unavailable"
            renamed, = (r for (kind, _), r in rows.items() if kind == "history_release")
            assert renamed["bundle_ids"] == []
        else:
            recovered = rows["bundle", bundle]
            assert set(cloud.public_patch_rows(rows)) == {
                key for kind, key in inventory if kind == "patch"
            }
            if scenario == "rediscovered_timeout":
                assert ("bundle", alias) not in rows
                assert json.loads(memory.verified_blob(document["ids"]))["bundle"] == reserved
                assert recovered["id"] == reserved[bundle]
                assert all(
                    rows[r["kind"], r["key"]] == r["data"] for r in tip
                    if r["kind"] in {"patch", "patch_package", "package"}
                )
            assert recovered["extraction_status"] == (
                "artifact_download_timeout" if download else "runtime_timeout"
            )
            assert recovered["file_hash"] == ("b" if replaced else "a") * 64
            assert recovered["metadata_status"] == "verified" and recovered["patch_list_available"]
            assert recovered["patch_count"] == 1 and recovered["packages"] == ["com.video"]
            if download:
                from scripts.validate_database import validate

                with monkeypatch.context() as scoped:
                    restored = tmp_path / "restored"
                    scoped.setattr(cloud, "ROOT", restored)
                    memory.download_catalog(document)
                    validate(restored)
            assert_recovered_indexes(memory, document, bundle, rows)
            # Compact inputs still record the most recent failed extraction.
            memory.download_catalog(document, refresh_inputs=True)
            if scenario == "rediscovered_timeout":
                restored_capture = notify.capture(tmp_path)
                assert notify.changes(restored_capture, verified_capture) == ([], [])
                assert restored_capture == verified_capture
            db.build_database(tmp_path, restore=False)
            memory.publish()
            following = memory.active()
            next_document = memory.document(following)
            memory.verify_database(following["seq"], next_document)
            again = {(r["kind"], r["key"]): r["data"] for r in memory.read_records(next_document)}
            assert again["bundle", bundle] == recovered
            assert inventory <= again.keys()
            assert_recovered_indexes(memory, next_document, bundle, again)
    elif scenario == "verified_empty":
        assert inventory.isdisjoint(rows)
        assert rows["bundle", bundle]["metadata_status"] == "verified"
    else:
        replacement, = (key for (kind, key), row in rows.items()
                        if kind == "bundle" and row["file_hash"] == "b" * 64)
        assert not any(r["bundle_id"] == replacement for (kind, _), r in rows.items()
                       if kind == "patch")


def test_restore_preserves_checkpoints_only_when_already_active(tmp_path, monkeypatch):
    from scripts.cloudflare_checkpoint import LEGACY_KEY, MANIFEST_KEY

    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    memory.publish()
    first = memory.active()
    original = memory.document(first)
    archive(tmp_path, [release(2)])
    memory.publish()
    memory.checkpoint()
    memory.objects[LEGACY_KEY] = b"old"
    memory.restore_generation(first, original, "RESTORE")
    assert memory.active() == first
    assert MANIFEST_KEY not in memory.objects and LEGACY_KEY not in memory.objects

    progress = tmp_path / "internal/cache/progress.json"
    progress.write_text('{"progress":42}')
    memory.checkpoint()
    progress.unlink()
    memory.objects[LEGACY_KEY] = b"retained"
    saved = memory.objects[MANIFEST_KEY]
    memory.restore_generation(first, original, "RESTORE")
    assert memory.objects.get(MANIFEST_KEY) == saved
    assert memory.objects.get(LEGACY_KEY) == b"retained"
    memory.restore_checkpoint()
    assert json.loads(progress.read_bytes()) == {"progress": 42}
    memory.sql("UPDATE catalog_records SET content_hash='broken' WHERE from_seq=?", [first["seq"]])
    with pytest.raises(cloud.GenerationMismatch):
        memory.restore_generation(first, original, "RESTORE")
    assert memory.objects[MANIFEST_KEY] == saved


def test_publication_after_rollback_uses_newest_physical_versions(tmp_path, monkeypatch):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    memory.publish()
    first = memory.active()
    archive(tmp_path, [release(1, body="second")])
    memory.publish()
    memory.sql("UPDATE catalog_state SET active_seq=? WHERE id=1", [first["seq"]])
    archive(tmp_path, [release(1, body="third")])
    memory.publish()
    seq = memory.active()["seq"]
    rows = memory.sql(
        "SELECT data FROM catalog_records WHERE kind='history_release'"
        " AND from_seq<=? AND (to_seq IS NULL OR to_seq>?)",
        [seq, seq],
    )
    assert len(rows) == 1
    assert json.loads(rows[0]["data"])["changelog"] == "third"


@pytest.mark.parametrize("interrupted", [False, True])
def test_damaged_tip_can_be_replayed_without_exposing_partial_cleanup(
    tmp_path, monkeypatch, interrupted
):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    memory.publish()
    first = memory.active()
    archive(tmp_path, [release(1, body="second")])
    memory.publish()
    tip = memory.active()
    memory.sql("UPDATE catalog_state SET active_seq=? WHERE id=1", [first["seq"]])
    memory.sql("UPDATE catalog_records SET content_hash='broken' WHERE from_seq=?", [tip["seq"]])
    if interrupted:
        cleanup = memory.cleanup_record_operations

        def partial_cleanup(operations):
            cleanup(operations[:1])
            raise RuntimeError("interrupted cleanup")

        monkeypatch.setattr(memory, "cleanup_record_operations", partial_cleanup)
        with pytest.raises(RuntimeError, match="interrupted cleanup"):
            memory.publish()
        assert memory.active() == first
        assert memory.sql("SELECT status FROM catalog_generations WHERE seq=?", [tip["seq"]]) == [
            {"status": "staging"}
        ]
        monkeypatch.setattr(memory, "cleanup_record_operations", cleanup)
    memory.publish()
    active = memory.active()
    assert active["generation"] == tip["generation"]
    memory.verify_database(active["seq"], memory.document(active))
    memory.verify_database(first["seq"], memory.document(first))


@pytest.mark.parametrize("interruption", [None, "retry", "different"])
def test_tip_repair_rewinds_across_pruned_generations(tmp_path, monkeypatch, interruption):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    records = cloud.catalog_records

    def versioned_records(root):
        manifest, rows = records(root)
        # One record reverts to its initial value, the other distinguishes the snapshots.
        metadata = [row for (kind, _), row in rows.items() if kind == "source_metadata"]
        metadata[0]["repo_stars"] = 2 if version == 2 else 1
        metadata[1]["repo_stars"] = version
        return manifest, rows

    monkeypatch.setattr(cloud, "catalog_records", versioned_records)
    for version in (1, 2, 3):
        memory.publish()
        assert memory.active()["seq"] == version
    tip = memory.active()
    memory.sql("UPDATE catalog_state SET active_seq=1 WHERE id=1")
    first = memory.active()
    version = 4
    memory.fail_insert = True
    with pytest.raises(RuntimeError, match="Interrupted import"):
        memory.publish()
    memory.fail_insert = False
    monkeypatch.setenv("CATALOG_RETENTION_GENERATIONS", "2")
    memory.prune("PRUNE")
    assert not memory.sql("SELECT seq FROM catalog_generations WHERE seq=2")
    assert memory.sql("SELECT rowid FROM catalog_records WHERE from_seq=2")
    memory.sql("UPDATE catalog_records SET content_hash='broken' WHERE from_seq=3")
    version = 3
    if interruption:
        cleanup = memory.cleanup_record_operations

        def partial_cleanup(operations):
            cleanup(operations[:1])
            raise RuntimeError("interrupted repair")

        with monkeypatch.context() as scoped:
            scoped.setattr(memory, "cleanup_record_operations", partial_cleanup)
            with pytest.raises(RuntimeError, match="interrupted repair"):
                memory.publish()
        assert memory.active() == first
        if interruption == "different":
            version = 5
    memory.publish()
    active = memory.active()
    if version == 3:
        assert active["generation"] == tip["generation"]
    memory.verify_database(active["seq"], memory.document(active))
    memory.verify_database(first["seq"], memory.document(first))


def test_publication_after_rollback_verifies_inherited_tip_records(tmp_path, monkeypatch):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    memory.publish()
    first = memory.active()
    archive(tmp_path, [release(1, body="second")])
    memory.publish()
    tip = memory.active()
    memory.sql("UPDATE catalog_state SET active_seq=? WHERE id=1", [first["seq"]])
    original = memory.sql(
        "SELECT content_hash FROM catalog_records WHERE kind='history_release' AND from_seq=?",
        [tip["seq"]],
    )
    update = "UPDATE catalog_records SET content_hash=? WHERE kind='history_release' AND from_seq=?"
    memory.sql(update, ["damaged", tip["seq"]])
    archive(tmp_path, [release(1, body="second"), release(2, body="third")])
    with pytest.raises(cloud.GenerationMismatch):
        memory.publish()
    assert memory.active() == first
    memory.verify_database(first["seq"], memory.document(first))
    memory.sql(update, [original[0]["content_hash"], tip["seq"]])
    memory.publish()
    active = memory.active()
    assert active["seq"] > tip["seq"]
    memory.verify_database(active["seq"], memory.document(active))


def test_reactivation_does_not_discard_tip_when_predecessor_is_also_damaged(tmp_path, monkeypatch):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    memory.publish()
    first = memory.active()
    archive(tmp_path, [release(1, body="second")])
    memory.publish()
    tip = memory.active()
    memory.sql("UPDATE catalog_state SET active_seq=? WHERE id=1", [first["seq"]])
    memory.sql("UPDATE catalog_records SET content_hash=? WHERE from_seq=? AND to_seq IS NULL",
               ["0" * 64, first["seq"]])
    before = memory.sql("SELECT * FROM catalog_records ORDER BY rowid")
    for _ in range(2):
        with pytest.raises(cloud.GenerationMismatch):
            memory.publish()
        assert memory.active() == first
        assert memory.sql("SELECT * FROM catalog_generations WHERE seq=?", [tip["seq"]]) == [tip]
        assert memory.sql("SELECT * FROM catalog_records ORDER BY rowid") == before


@pytest.mark.parametrize("unbound", [False, True])
def test_checkpoint_rejects_reused_sequence_numbers(tmp_path, monkeypatch, unbound):
    from scripts.cloudflare_checkpoint import MANIFEST_KEY

    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    memory.publish()
    progress = tmp_path / "internal/cache/progress.json"
    progress.write_text('{"old":true}')
    memory.checkpoint()
    progress.unlink()
    memory.restore_checkpoint()
    assert json.loads(progress.read_bytes()) == {"old": True}
    progress.unlink()
    if unbound:
        manifest = json.loads(memory.objects[MANIFEST_KEY])
        manifest.pop("catalog_generations")
        memory.objects[MANIFEST_KEY] = cloud.encode(manifest)
    memory.sql("UPDATE catalog_generations SET generation=? WHERE seq=1", ["a" * 24])
    memory.restore_checkpoint()
    assert not progress.exists()


@pytest.mark.parametrize("unbound", [False, True])
def test_maintenance_checkpoint_rebuilds_skipped_history(tmp_path, monkeypatch, unbound):
    from scripts.cloudflare_checkpoint import MANIFEST_KEY

    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    memory.publish()
    db.restore_catalog_cache(tmp_path)
    (tmp_path / "internal/cache/stale.json").write_text("{}")
    memory.checkpoint()
    if unbound:
        manifest = json.loads(memory.objects[MANIFEST_KEY])
        manifest.pop("catalog_generations")
        memory.objects[MANIFEST_KEY] = cloud.encode(manifest)
    else:
        archive(tmp_path, [release(1, body="new snapshot")])
        memory.publish()
    runner = tmp_path / "fresh"
    (runner / "config").mkdir(parents=True)
    for path in (tmp_path / "config").glob("*.json"):
        (runner / "config" / path.name).write_bytes(path.read_bytes())
    monkeypatch.setattr(cloud, "ROOT", runner)
    memory.download_catalog(memory.document(memory.active()), refresh_inputs=True)
    memory.restore_checkpoint()
    assert not (runner / "internal/cache/stale.json").exists()
    workflow = Path(__file__).resolve().parents[1] / ".github/workflows/catalog-cloudflare.yml"
    resume = "python -m scripts.cloudflare_catalog resume"
    commands = workflow.read_text(encoding="utf-8").split(resume, 1)[1].split("- name:", 1)[0]
    assert "python -m scripts.generate_database --prepare" in commands
    db.restore_catalog_cache(runner)
    memory.checkpoint()
    saved = json.loads(memory.objects[MANIFEST_KEY])
    for name in ("sources.json", "releases.json"):
        assert "internal/cache/history/" + name in saved["files"]
    assert "internal/cache/stale.json" not in saved["files"]


def test_reactivation_read_error_preserves_verified_tip(tmp_path, monkeypatch):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    memory.publish()
    first = memory.active()
    archive(tmp_path, [release(1, body="second")])
    memory.publish()
    tip = memory.active()
    memory.sql("UPDATE catalog_state SET active_seq=? WHERE id=1", [first["seq"]])
    before = memory.sql("SELECT * FROM catalog_records ORDER BY rowid")
    sql = memory.sql

    def interrupted(statement, params=()):
        if statement.startswith("SELECT kind,record_key,content_hash"):
            raise json.JSONDecodeError("truncated response", "", 0)
        return sql(statement, params)

    monkeypatch.setattr(memory, "sql", interrupted)
    with pytest.raises(json.JSONDecodeError):
        memory.publish()
    assert memory.active() == first
    assert memory.sql("SELECT * FROM catalog_generations WHERE seq=?", [tip["seq"]]) == [tip]
    assert memory.sql("SELECT * FROM catalog_records ORDER BY rowid") == before


@pytest.mark.parametrize("external", [False, True])
def test_restore_rejects_modified_body_with_unchanged_hash(tmp_path, monkeypatch, external):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    memory.publish()
    first = memory.active()
    archive(tmp_path, [release(1, body="new notes" * (100_000 if external else 1))])
    memory.publish()
    tip = memory.active()
    document = memory.document(tip)
    memory.sql("UPDATE catalog_state SET active_seq=? WHERE id=1", [first["seq"]])
    memory.verify_database(tip["seq"], document)
    field = "document_key" if external else "changelog"
    memory.sql(
        "UPDATE catalog_records SET data=json_set(data,?,'damaged') "
        "WHERE kind='history_release' AND from_seq=?",
        ["$." + field, tip["seq"]],
    )
    with pytest.raises(cloud.GenerationMismatch):
        memory.restore_generation(tip, document, "RESTORE")
    assert memory.active() == first


def test_restore_rejects_ambiguous_legacy_document_key(tmp_path, monkeypatch):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    archive(tmp_path, [release(1, body="new notes" * 100_000)])
    memory.publish()
    tip = memory.active()
    document = memory.document(tip)
    row, = memory.sql("SELECT rowid,data FROM catalog_records WHERE kind='history_release'")
    original = json.loads(row["data"])
    legacy = json.dumps(original, indent=2)
    update = "UPDATE catalog_records SET data=? WHERE rowid=?"
    memory.sql(update, [legacy, row["rowid"]])
    memory.verify_database(tip["seq"], document)
    # SQLite can read the first document key while Python silently keeps the last.
    damaged = '{"document_key":"' + "0" * 64 + '",' + legacy[1:]
    assert json.loads(damaged) == original and original["document_key"] != "0" * 64
    memory.sql(update, [damaged, row["rowid"]])
    with pytest.raises(cloud.GenerationMismatch):
        memory.restore_generation(tip, document, "RESTORE")


def test_restore_rejects_duplicate_visible_versions_at_page_boundary(tmp_path, monkeypatch):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    memory.publish()
    first = memory.active()
    archive(tmp_path, [release(1, body="second")])
    memory.publish()
    tip = memory.active()
    document = memory.document(tip)
    rows = [{"kind": "app", "key": f"{i:04}", "data": {"id": i}} for i in range(1000)]
    memory.sql("DELETE FROM catalog_records")
    memory.insert_rows([
        ("app", item["key"], 1, json.dumps(item["data"]), cloud.record_hash(item["data"]))
        for item in rows
    ])
    memory.insert_rows([("app", "0999", 2, '{"id":999}', cloud.record_hash({"id": 999}))])
    memory.sql("UPDATE catalog_records SET to_seq=NULL WHERE record_key='0999'")
    memory.sql("UPDATE catalog_state SET active_seq=? WHERE id=1", [first["seq"]])
    monkeypatch.setattr(memory, "verify_document", lambda doc: doc)
    monkeypatch.setattr(memory, "iter_records", lambda doc: iter(rows))
    with pytest.raises(ValueError, match="D1 generation"):
        memory.restore_generation(tip, document, "RESTORE")
    assert memory.active() == first


def test_retired_records_and_relationships_remain_recoverable(tmp_path, monkeypatch):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    memory.publish()
    original = memory.read_records(memory.document(memory.active()))
    baseline = {(row["kind"], row["key"]) for row in original if row["kind"] != "refresh_jobs"}
    inventory = json.loads((tmp_path / "config/sources.json").read_bytes())
    from scripts.release_history import save_history

    reconcile_archive(tmp_path, inventory, {SOURCE: [], "https://gitlab.com/team/empty": []})
    save_history(tmp_path, inventory, {SOURCE: [], "https://gitlab.com/team/empty": []})
    db.build_database(tmp_path)
    memory.publish()
    document = memory.document(memory.active())
    records = memory.read_records(document)
    assert baseline <= {(row["kind"], row["key"]) for row in records}
    assert all(row["data"]["enabled"] for row in records if row["kind"] == "source")
    assert all(not row["data"]["is_latest"] for row in records if row["kind"] == "bundle")
    memory.verify_database(memory.active()["seq"], document)


def test_oversized_originals_verify_and_rebuild_from_r2(tmp_path, monkeypatch):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    archive(tmp_path, [release(1, body="Original 🌍 notes\n" * 40000)])
    memory.publish()
    document = memory.document(memory.active())
    row = json.loads(
        memory.sql("SELECT data FROM catalog_records WHERE kind='history_release'")[0]["data"]
    )
    assert "document_key" in row
    assert "changelog" not in row
    assert json.loads(memory.get("objects/" + row["document_key"]))["changelog"].startswith(
        "Original 🌍"
    )
    object_key = "objects/" + row["document_key"]
    reads = []
    transfers = memory.transfers()
    get = transfers.get

    def track_get(key):
        reads.append(key)
        return get(key)

    monkeypatch.setattr(transfers, "get", track_get)
    memory.verify_document(document)
    assert reads.count(object_key) == 1
    memory.verify_database(memory.active()["seq"], document)
    with pytest.raises(ValueError, match="REBUILD"):
        memory.rebuild(document, None)
    uploads = memory.transfers().metrics["object_uploads"]
    memory.rebuild(document, "REBUILD")
    assert memory.transfers().metrics["object_uploads"] == uploads
    memory.verify_database(1, document)
    # Older backups lack the external-object index, but verification still
    # proves their originals exist before rebuilding.
    legacy = {key: value for key, value in document.items() if key != "record_objects"}
    memory.rebuild(legacy, "REBUILD")
    assert memory.transfers().metrics["object_uploads"] == uploads
    memory.verify_database(1, legacy)
    memory.objects["objects/" + row["document_key"]] = b"corrupt"
    with pytest.raises(ValueError, match="integrity"):
        memory.verify_document(document)


def test_retention_dry_run_and_active_rollback_protection(tmp_path, monkeypatch):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    memory.publish()
    first = memory.active()
    for number in range(2, 5):
        archive(tmp_path, [release(1, body=str(number))])
        memory.publish()
    newest = memory.active()
    monkeypatch.setenv("CATALOG_RETENTION_GENERATIONS", "2")
    memory.sql("UPDATE catalog_state SET active_seq=? WHERE id=1", [first["seq"]])

    class S3:
        def get_paginator(self, name):
            return self

        def paginate(self, **kwargs):
            return [{"Contents": [{"Key": key} for key in memory.objects]}]

        def delete_object(self, **kwargs):
            del memory.objects[kwargs["Key"]]

        def delete_objects(self, **kwargs):
            for row in kwargs["Delete"]["Objects"]:
                del memory.objects[row["Key"]]
            return {}

    memory.s3 = S3()
    memory.bucket = "test"
    before = set(memory.objects)
    memory.prune(None)
    assert set(memory.objects) == before
    memory.prune("PRUNE")
    assert set(memory.objects) < before
    assert memory.active() == first
    for generation in (first, newest):
        document = memory.verify_document(memory.document(generation))
        memory.verify_database(generation["seq"], document)


def test_cloud_refresh_checkpoints_periodically_without_building_or_pushing(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from scripts import run_catalog_refresh as refresh

    uploads = []
    clock = [1000]
    monkeypatch.setattr(refresh, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(
        cloud, "Cloud",
        lambda: SimpleNamespace(
            checkpoint=lambda *, cleanup_obsolete: uploads.append((clock[0], cleanup_obsolete))
        ),
    )
    monkeypatch.setattr(
        refresh, "build_database", lambda *a, **k: pytest.fail("Cloud checkpoint rebuilt catalog")
    )
    state = refresh.Refresh(tmp_path, cloudflare=True)
    monkeypatch.setattr(state, "push", lambda: pytest.fail("Cloud checkpoint pushed Git"))
    state.checkpoint(force=True)
    clock[0] += 2
    state.checkpoint()
    assert len(uploads) == 1
    clock[0] += 300
    state.checkpoint()
    assert uploads == [(1000, False), (1302, False)]


def test_refresh_timing_reports_stage_without_command_or_error_details(capsys, monkeypatch):
    from scripts import run_catalog_refresh as refresh

    times = iter([10.0, 12.3456, 20.0, 20.0])
    monkeypatch.setattr(refresh.time, "monotonic", lambda: next(times))
    with pytest.raises(ValueError, match="private detail"), refresh.refresh_timing("discovery"):
        raise ValueError("private detail")
    with refresh.refresh_timing("validation"):
        pass
    captured = capsys.readouterr()
    assert captured.err == ""
    assert "private detail" not in captured.out
    records = [json.loads(line) for line in captured.out.splitlines()]
    assert all(set(record) == {"refresh_timing"} for record in records)
    events = [record["refresh_timing"] for record in records]
    assert [event["stage"] for event in events] == ["discovery", "validation"]
    assert [event["elapsed_seconds"] for event in events] == [2.346, 0.0]
    assert all(set(event) == {"stage", "elapsed_seconds"} for event in events)


def test_refresh_timing_ignores_closed_log_output(monkeypatch):
    from scripts import run_catalog_refresh as refresh

    def broken(*args, **kwargs):
        raise BrokenPipeError("closed")

    monkeypatch.setattr("builtins.print", broken)
    with pytest.raises(ValueError, match="private detail"), refresh.refresh_timing("discovery"):
        raise ValueError("private detail")
    with refresh.refresh_timing("validation"):
        pass


def test_refresh_run_emits_timing_for_each_stage(tmp_path, monkeypatch, capsys):
    from scripts import (
        prepare_refresh,
        refresh_issues,
        source_cleanup,
    )
    from scripts import (
        run_catalog_refresh as refresh,
    )

    monkeypatch.setattr(source_cleanup, "clean_inputs", lambda root: None)
    monkeypatch.setattr(refresh, "restore_catalog_cache", lambda root: None)
    monkeypatch.setattr(refresh, "write_extraction_policy", lambda root: None)
    monkeypatch.setattr(prepare_refresh, "prepare_extraction", lambda root: None)
    monkeypatch.setattr(refresh_issues, "extraction_issues", lambda *args: None)
    monkeypatch.setattr(refresh_issues, "read_issues", lambda root: [])
    monkeypatch.setattr(refresh.subprocess, "run", lambda *args, **kwargs: None)
    monkeypatch.setattr(refresh, "build_database", lambda *args, **kwargs: None)
    monkeypatch.setattr(refresh, "validate", lambda *args, **kwargs: None)
    monkeypatch.setattr(refresh, "build_site", lambda *args, **kwargs: None)
    wrapper = tmp_path / "bundle-parser" / "gradlew"
    wrapper.parent.mkdir(parents=True)
    wrapper.write_bytes(b"")
    state = refresh.Refresh(tmp_path, cloudflare=True)
    monkeypatch.setattr(state, "phase", lambda *args, **kwargs: None)
    monkeypatch.setattr(state, "checkpoint", lambda *args, **kwargs: None)

    state._run()

    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert all(set(record) == {"refresh_timing"} for record in records)
    assert [record["refresh_timing"]["stage"] for record in records] == [
        "restore_inputs", "discovery", "source_metadata", "prepare_extraction",
        "extraction", "app_metadata", "final_checkpoint", "build_database",
        "validation", "build_site",
    ]


def test_cloudflare_retries_accept_second_or_date_retry_after(monkeypatch):
    from types import SimpleNamespace

    def response(status, headers=None, body=None):
        return SimpleNamespace(
            status_code=status,
            headers=headers or {},
            is_success=200 <= status < 300,
            json=lambda: body or {},
        )

    cloud_api = cloud.Cloud.__new__(cloud.Cloud)
    replies = [
        response(429, {"Retry-After": "7"}),
        response(503, {"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}),
        response(502, {"Retry-After": "\u0663\u0660"}),
        response(200, body={"success": True, "result": ["ok"]}),
    ]
    cloud_api.http = SimpleNamespace(request=lambda *args, **kwargs: replies.pop(0))
    delays = []
    monkeypatch.setattr(cloud.random, "uniform", lambda low, high: 0)
    monkeypatch.setattr(cloud.time, "sleep", delays.append)
    assert cloud_api.api("GET", "/user") == ["ok"]
    assert delays == [7, 2, 4]


def test_checkpoint_validates_json_before_replacing_saved_progress(tmp_path, monkeypatch):
    from scripts.cloudflare_checkpoint import document, payloads

    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    folder = tmp_path / "internal/cache"
    folder.mkdir(parents=True)
    (folder / "valid.json").write_text('{"progress": 1}')
    memory.checkpoint()
    previous = memory.objects["checkpoints/latest.json"]
    entries = payloads(memory, tmp_path, document(memory, tmp_path))
    assert json.loads(entries["internal/cache/valid.json"]) == {"progress": 1}
    (folder / "partial.json").write_text('{"unfinished":')
    with pytest.raises(ValueError):
        memory.checkpoint()
    assert memory.objects["checkpoints/latest.json"] == previous


@pytest.mark.parametrize("relative_root", [False, True])
def test_checkpoint_merges_published_and_unpublished_numeric_ids(
    tmp_path, monkeypatch, relative_root
):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    ids = tmp_path / "database/ids.json"
    ids.parent.mkdir(parents=True)
    saved = {"source": {"first": 1}, "bundle": {"old": 1, "pending": 3}}
    ids.write_text(json.dumps(saved))
    memory.checkpoint()
    current = {"source": {"first": 1, "second": 2}, "bundle": {"old": 1, "new": 2}}
    ids.write_text(json.dumps(current))
    if relative_root:
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(cloud, "ROOT", Path("."))
    memory.restore_checkpoint()
    assert json.loads(ids.read_text()) == {
        "source": {"first": 1, "second": 2},
        "bundle": {"old": 1, "new": 2, "pending": 3},
    }


@pytest.mark.parametrize("saved", [{"first": 2}, {"other": 1}, {"first": True}])
def test_conflicting_checkpoint_ids_leave_local_files_unchanged(tmp_path, monkeypatch, saved):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    ids = tmp_path / "database/ids.json"
    ids.parent.mkdir(parents=True)
    ids.write_text(json.dumps({"source": saved}))
    cache = tmp_path / "internal/cache/progress.json"
    cache.parent.mkdir(parents=True)
    cache.write_text('{"checkpoint": true}')
    memory.checkpoint()
    ids.write_text('{"source": {"first": 1}}')
    cache.write_text('{"published": true}')
    with pytest.raises(ValueError):
        memory.restore_checkpoint()
    assert json.loads(ids.read_text()) == {"source": {"first": 1}}
    assert json.loads(cache.read_text()) == {"published": True}


@pytest.mark.parametrize("refresh_inputs", [False, True])
def test_rollback_download_reserves_ids_from_newer_ready_generations(
    tmp_path, monkeypatch, refresh_inputs
):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    memory.publish()
    first = memory.active()
    ids_path = tmp_path / "database/ids.json"
    identifiers = json.loads(ids_path.read_text())
    package_ids = identifiers["package"]
    reserved = max(package_ids.values()) + 1
    package_ids['["com.retained","1.0"]'] = reserved
    ids_path.write_text(json.dumps(identifiers))
    db.build_database(tmp_path)
    memory.publish()
    newest = memory.active()
    assert newest["seq"] > first["seq"]
    memory.sql("UPDATE catalog_state SET active_seq=? WHERE id=1", [first["seq"]])
    ids_path.unlink()  # Simulate a fresh checkout with no recent checkpoint.
    memory.download_catalog(memory.document(first), refresh_inputs=refresh_inputs)
    recovered = json.loads(ids_path.read_text())
    assert recovered["package"]['["com.retained","1.0"]'] == reserved
    assert all(
        recovered[table][key] == value
        for table, mapping in identifiers.items()
        for key, value in mapping.items()
    )


def test_lost_checkpoint_does_not_leave_removed_sources_configured(tmp_path, monkeypatch):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    memory.publish()
    (tmp_path / "internal/cache/history/archive.json").unlink()
    inventory = {"empty-dev": {"patches": "https://gitlab.com/team/empty", "prerelease": True}}
    (tmp_path / "config/sources.json").write_text(json.dumps(inventory))
    reconcile_archive(tmp_path, inventory, {"https://gitlab.com/team/empty": []})
    db.build_database(tmp_path)
    memory.publish()
    records = memory.read_records(memory.document(memory.active()))
    assert not any(item["kind"] == "history_source" and item["key"] == SOURCE for item in records)
    assert not any(item["kind"] == "history_release" for item in records)
    assert len(memory.sql("SELECT * FROM catalog_generations")) == 1


def test_cloud_refresh_stops_if_discovery_crashes_before_reconciliation(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from scripts import run_catalog_refresh as refresh

    catalog(tmp_path)  # A previously complete inventory must not hide the failed new check.
    monkeypatch.setattr(refresh, "restore_catalog_cache", lambda root: None)
    monkeypatch.setattr(
        refresh.subprocess,
        "Popen",
        lambda *a, **k: SimpleNamespace(poll=lambda: 1, returncode=1),
    )
    monkeypatch.setattr(
        refresh.subprocess,
        "run",
        lambda *a, **k: pytest.fail("Refresh continued after failed upstream reconciliation"),
    )
    state = refresh.Refresh(tmp_path, cloudflare=True)
    monkeypatch.setattr(state, "checkpoint", lambda *a, **k: None)
    with pytest.raises(RuntimeError, match="BUNDLES refresh exited"):
        state._run()
    assert state.jobs[0]["status"] == "FAILED"


@pytest.mark.parametrize("previous", ["missing", "removed", "disabled"])
def test_publication_requires_current_enabled_source_coverage(tmp_path, monkeypatch, previous):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    memory.publish()
    active = memory.active()
    objects = dict(memory.objects)
    path = tmp_path / "config/sources.json"
    inventory = json.loads(path.read_text())
    new_source = "https://github.com/owner/new"
    archive_path = tmp_path / "internal/cache/history/archive.json"
    saved = json.loads(archive_path.read_text())
    if previous != "missing":
        saved["sources"][new_source] = {
            "source_url": new_source,
            "configured": previous == "disabled",
            "required": previous != "disabled",
            "status": previous,
        }
        archive_path.write_text(json.dumps(saved))
    inventory["new"] = {"patches": new_source, "disabled": False}
    path.write_text(json.dumps(inventory))
    db.build_database(tmp_path)
    with pytest.raises(ValueError, match="incomplete"):
        memory.publish()
    assert memory.active() == active
    assert memory.objects == objects
    reconcile_archive(
        tmp_path,
        inventory,
        {
            SOURCE: [release(1)],
            "https://gitlab.com/team/empty": [],
            new_source: [],
        },
    )
    memory.publish()
    assert memory.document(memory.active())["complete"] is True


@pytest.mark.parametrize("completeness", [0, 4])
def test_repaired_public_inventory_does_not_restore_old_helpers_from_d1(
    tmp_path, monkeypatch, completeness
):
    from test_generate_database import write

    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    folder = tmp_path / "internal/cache/bundles/demo-patch-bundles"
    helper = {"name": None, "compatiblePackages": {"com.helper.only": None}}
    for repaired in (False, True):
        for channel in ("latest", "stable"):
            path = folder / f"demo-{channel}-patches-list.json"
            payload = db.read_json(path)
            if repaired:
                payload["patches"][0]["loader_excluded"] = True
            else:
                payload["patches"].insert(0, helper.copy())
            write(path, payload)
            status_path = folder / f"demo-{channel}-extraction.json"
            status = db.read_json(status_path)
            status.update(patch_list_hash=db.digest(path.read_bytes()),
                          completeness_version=completeness if repaired else 0)
            write(status_path, status)
        db.build_database(tmp_path, restore=False)
        memory.publish()
        records = memory.read_records(memory.document(memory.active()))
        patches = [row["data"] for row in records if row["kind"] == "patch"]
        if not repaired:
            assert len(patches) == 2
            named_id = next(p["id"] for p in patches if p["name"])
        else:
            assert len(patches) == 1 and patches[0]["name"] == "Hide ads"
            assert patches[0]["id"] == named_id
            assert all(row["data"]["name"] != "com.helper.only"
                       for row in records if row["kind"] == "package")
            assert all(row["key"] != "com.helper.only"
                       for row in records if row["kind"] == "app")
            memory.verify_database(memory.active()["seq"], memory.document(memory.active()))


@pytest.mark.parametrize("current", [
    {"download_url": "https://example.test/patches.rvp"},
    {"download_url": "https://mirror.test/patches.rvp", "file_hash": "AB" * 32},
    {"download_url": "https://mirror.test/patches.rvp", "provider_digest": "sha256:" + "AB" * 32},
    {"download_url": "https://mirror.test/patches.rvp", "provider_digest": "sha256:" + "AB" * 32,
     "file_hash": "CD" * 32, "extraction_status": "artifact_digest_mismatch"},
    {"download_url": "https://mirror.test/patches.rvp", "file_hash": "AB" * 32,
     "provider_digest": "new-revision", "extracted_provider_digest": "new-revision"},
])
def test_missing_extraction_or_matching_mirror_keeps_retained_inventory(current):
    previous = {
        "file_hash": "ab" * 32, "provider_digest": "opaque-revision",
        "download_url": "https://example.test/patches.rvp",
    }
    assert not cloud.bundle_artifact_changed(previous, current)


@pytest.mark.parametrize("case", [
    "locked", "copied_hash", "deleted", "digest", "edited", "older", "newer",
])
def test_pending_retirement_excludes_only_superseded_inventory(tmp_path, monkeypatch, case):
    from test_generate_database import write

    from scripts.refresh_app_metadata import fresh_packages
    from scripts.refresh_issues import extraction_issues, read_issues

    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    memory.publish()
    folder = tmp_path / "internal/cache/bundles/demo-patch-bundles"
    for path in folder.glob("*-patches-list.json"):
        proof = path.with_name(path.name.replace("-patches-list", "-extraction"))
        if case in {"older", "newer"} and "stable" in path.name:
            if case == "newer":
                write(proof, {**db.read_json(proof), "attempted_at": "2026-09-02T00:00:00Z"})
            continue
        digest = "sha256:" + "b" * 64 if case == "digest" else None
        if digest:
            raw = path.with_name(path.name.replace("-patches-list", "-patches-bundle"))
            write(raw, {**db.read_json(raw), "provider_digest": digest})
        write(proof, {
            **db.read_json(proof), "status": "inventory_retirement_pending", "terminal": False,
            "file_hash": "a" * 64 if case == "copied_hash" else None, "patch_list_hash": None,
            "provider_digest": digest, "runtime": None, "retained_audit_file_hash": "a" * 64,
            "retained_audit_list_hash": db.digest(path.read_bytes()),
            "attempted_at": "2026-09-01T00:00:00Z", "fallback_patch_count": 1,
        })
        if case == "deleted":
            path.unlink()
        elif case == "edited":
            write(path, {**db.read_json(path), "patches": [{"name": "Independent"}]})

    expected = {"edited": ["Independent"], "newer": ["Hide ads"]}.get(case, [])
    manifest = db.build_database(tmp_path, restore=False)
    memory.publish()
    document = memory.document(memory.active())
    records, _ = memory.publication_records(document)
    bundle, = (row for (kind, _), row in records.items() if kind == "bundle")
    assert [row["name"] for (kind, _), row in records.items() if kind == "patch"] == expected
    assert manifest["counts"]["patches"] == len(expected) and document["patch_indexes_aligned"]
    assert bundle["need_patches_update"] is (case != "newer")
    expected_status = {"edited": "unverified", "newer": "verified"}.get(case, "missing")
    assert bundle["metadata_status"] == expected_status
    assert bundle["file_hash"] == ("a" * 64 if case == "newer" else None)
    if case == "locked":
        assert not fresh_packages(tmp_path)
        extraction_issues(tmp_path, "2026-08-31T00:00:00Z")
        assert {issue["phase"] for issue in read_issues(tmp_path)} == {"Patch extraction"}
        assert len(list(folder.glob("*-patches-list.json"))) == 2


@pytest.mark.parametrize("pending", ["latest", "stable"])
@pytest.mark.parametrize("retry", ["older", "newer", "edited", "different", "missing"])
def test_timeout_cannot_republish_a_retired_alias(tmp_path, monkeypatch, pending, retry):
    from test_generate_database import write

    from scripts.refresh_app_metadata import fresh_packages

    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    memory.publish()
    folder = tmp_path / "internal/cache/bundles/demo-patch-bundles"
    for path in folder.glob("*-patches-list.json"):
        proof = path.with_name(path.name.replace("-patches-list", "-extraction"))
        bound = db.digest(path.read_bytes())
        marker = pending in path.name
        if not marker and retry in {"edited", "different"}:
            write(path, {
                **db.read_json(path), "patches": [
                    {"name": "Independent", "compatiblePackages": {"com.other": None}},
                ],
            })
            if retry == "different":
                bound = db.digest(path.read_bytes())
        elif not marker and retry == "missing":
            path.unlink()
        older = retry == "older" or (retry == "different" and pending == "stable")
        day = "02" if marker else "01" if older else "03"
        owner = "b" if not marker and retry == "different" else "a"
        write(proof, {
            **db.read_json(proof), "file_hash": None, "runtime": None, "patch_list_hash": None,
            "status": "inventory_retirement_pending" if marker else "artifact_download_timeout",
            "retained_audit_file_hash": owner * 64, "retained_audit_list_hash": bound,
            "attempted_at": f"2026-09-{day}T00:00:00Z",
        })

    keep = retry in {"edited", "different"}
    manifest = db.build_database(tmp_path, restore=False)
    memory.publish()
    document = memory.document(memory.active())
    records, _ = memory.publication_records(document)
    bundle, = (row for (kind, _), row in records.items() if kind == "bundle")
    assert manifest["counts"]["patches"] == int(keep)
    assert bundle["metadata_status"] == ("unverified" if keep else "missing")
    assert bundle["file_hash"] is None and bundle["need_patches_update"]
    assert [row["name"] for (kind, _), row in records.items() if kind == "patch"] == (
        ["Independent"] if keep else []
    )
    assert document["patch_indexes_aligned"]
    assert set(fresh_packages(tmp_path)) == ({"com.other"} if keep else set())
    assert {row["name"] for (kind, _), row in records.items() if kind == "package"} == (
        {"com.other"} if keep else set()
    )
    history = db.read_json(tmp_path / "database" / manifest["snapshot"] / "history.json")
    item, = history.values()
    assert item.get("retained_audit_file_hash") == ("b" * 64 if retry == "different" else None)


@pytest.mark.parametrize("proof_type", ["verified", "retry", "legacy"])
def test_unprocessed_checksum_replacement_excludes_bound_list(tmp_path, monkeypatch, proof_type):
    from test_generate_database import write

    from scripts.refresh_app_metadata import fresh_packages

    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    folder = tmp_path / "internal/cache/bundles/demo-patch-bundles"
    if proof_type == "legacy":
        for proof in folder.glob("*-extraction.json"):
            status = db.read_json(proof)
            del status["runtime"]
            write(proof, status)
        assert db.build_database(tmp_path, restore=False)["counts"]["patches"] == 1
    elif proof_type == "retry":
        for proof in folder.glob("*-extraction.json"):
            status = db.read_json(proof)
            write(proof, {
                **status, "status": "artifact_download_timeout", "runtime": None,
                "file_hash": None, "patch_list_hash": None, "retained_audit_file_hash": "a" * 64,
                "retained_audit_list_hash": status["patch_list_hash"],
            })
        db.build_database(tmp_path, restore=False)
    memory.publish()
    for path in folder.glob("*-patches-bundle.json"):
        write(path, {**db.read_json(path), "provider_digest": " SHA256:" + "B" * 64 + " "})
    manifest = db.build_database(tmp_path, restore=False)
    memory.publish()
    document = memory.document(memory.active())
    records, _ = memory.publication_records(document)
    bundle, = (row for (kind, _), row in records.items() if kind == "bundle")
    assert not manifest["counts"]["patches"] and document["patch_indexes_aligned"]
    assert bundle["metadata_status"] == "missing" and bundle["need_patches_update"]
    assert bundle["file_hash"] is None and not fresh_packages(tmp_path)
    assert not any(kind in {"patch", "patch_package"} for kind, _ in records)
    assert len(list(folder.glob("*-patches-list.json"))) == 2


@pytest.mark.parametrize("observed", ["a", "b"])
def test_download_after_hashless_timeout_checks_last_artifact(tmp_path, monkeypatch, observed):
    from test_generate_database import snapshot, write

    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    folder = tmp_path / "internal/cache/bundles/demo-patch-bundles"
    proofs = list(folder.glob("*-extraction.json"))
    for proof in proofs:
        write(proof, {**db.read_json(proof), "attempted_at": "2026-09-01T00:00:00Z"})
    db.build_database(tmp_path, restore=False)
    memory.publish()
    for path in folder.glob("*-patches-list.json"):
        path.unlink()
    for proof in proofs:
        write(proof, {
            **db.read_json(proof), "status": "artifact_download_timeout", "runtime": None,
            "file_hash": None, "patch_list_hash": None, "attempted_at": "2026-09-02T00:00:00Z",
        })
    base, (bundle,) = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    item, = db.read_json(base / "history.json").values()
    assert bundle["file_hash"] is None and item["last_observed_artifact"]["file_hash"] == "a" * 64
    memory.publish()
    rows, _ = memory.publication_records(memory.document(memory.active()))
    assert sum(kind == "patch" for kind, _ in rows) == 1
    write(proofs[0], {
        **db.read_json(proofs[0]), "status": "runtime_parsing_failure", "file_hash": observed * 64,
        "attempted_at": "2026-09-03T00:00:00Z",
    })
    db.build_database(tmp_path, restore=False)
    memory.publish()
    rows, _ = memory.publication_records(memory.document(memory.active()))
    keep = observed == "a"
    assert sum(kind == "patch" for kind, _ in rows) == int(keep)
    assert sum(kind == "patch_package" for kind, _ in rows) == 2 * int(keep)


@pytest.mark.parametrize("outcome", ["rejected", "retry", "restored", "confirmed", "unrelated"])
def test_observed_replacement_cannot_revive_retired_patches(tmp_path, monkeypatch, outcome):
    from test_generate_database import snapshot, write

    from scripts.refresh_app_metadata import fresh_packages

    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    memory.publish()
    folder = tmp_path / "internal/cache/bundles/demo-patch-bundles"
    stable = folder / "demo-stable-extraction.json"
    other = folder / "demo-stable-patches-list.json"
    original, patches = db.read_json(stable), other.read_bytes()
    retry = {
        **original, "status": "artifact_unavailable", "file_hash": None, "runtime": None,
        "patch_list_hash": None, "attempted_at": "2026-08-31T00:00:00Z",
    }
    # A transient failure preserves the exact inventory without claiming an observation.
    for path in folder.glob("*-extraction.json"):
        write(path, {
            **retry, "retained_audit_file_hash": original["file_hash"],
            "retained_audit_list_hash": original["patch_list_hash"],
        })
    db.build_database(tmp_path, restore=False)
    memory.publish()
    rows, _ = memory.publication_records(memory.document(memory.active()))
    assert sum(kind == "patch" for kind, _ in rows) == 1

    retired = {original["file_hash"]: "2026-09-01T00:00:00Z"}
    for path in folder.glob("*-extraction.json"):
        path.with_name(path.name.replace("-extraction", "-patches-list")).unlink()
        write(path, {
            **retry, "status": "runtime_parsing_failure", "file_hash": "b" * 64,
            "attempted_at": "2026-09-01T00:00:00Z", "retired_inventories": retired,
        })
    manifest = db.build_database(tmp_path, restore=False)
    memory.publish()
    if outcome == "restored":
        (tmp_path / "internal").rename(tmp_path / "saved")
        db.restore_catalog_cache(tmp_path)
        archive(tmp_path, [release(1)])
        restored = list((tmp_path / "internal/cache").glob("*/*/*-extraction.json"))
        assert restored and all(
            db.read_json(p).get("retired_inventories") == retired for p in restored
        )
    if outcome != "rejected":
        for path in folder.glob("*-extraction.json"):
            write(path, {**retry, "attempted_at": "2026-09-03T00:00:00Z"})
        other.write_bytes(patches)
        if outcome == "confirmed":
            original["attempted_at"] = "2026-09-02T00:00:00Z"
        if outcome == "unrelated":
            original["file_hash"] = "c" * 64
        write(stable, original)
        assert bool(fresh_packages(tmp_path)) == (outcome in {"confirmed", "unrelated"})
        manifest = db.build_database(tmp_path, restore=False)
        memory.publish()
    document = memory.document(memory.active())
    rows, _ = memory.publication_records(document)
    keep = outcome in {"confirmed", "unrelated"}
    directory, (bundle,) = snapshot(tmp_path, manifest)
    assert manifest["counts"]["patches"] == int(keep)
    assert sum(kind == "patch" for kind, _ in rows) == int(keep)
    assert sum(kind == "patch_package" for kind, _ in rows) == 2 * int(keep)
    assert document["patch_indexes_aligned"]
    assert "retired_inventories" not in bundle
    item, = db.read_json(directory / "history.json").values()
    assert item.get("retired_inventories") == (None if outcome == "confirmed" else retired)


@pytest.mark.parametrize("runtime_timeout", [False, True])
def test_reconfirmed_owner_survives_older_sibling_retries(tmp_path, monkeypatch, runtime_timeout):
    from test_generate_database import write

    from scripts.refresh_app_metadata import fresh_packages

    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    memory.publish()
    folder = tmp_path / "internal/cache/bundles/demo-patch-bundles"
    latest = folder / "demo-latest-extraction.json"
    stable = folder / "demo-stable-extraction.json"
    original = db.read_json(stable)
    (folder / "demo-latest-patches-list.json").unlink()
    retry = {
        **original, "status": "artifact_unavailable", "runtime": None,
        "file_hash": None, "patch_list_hash": None, "attempted_at": "2026-09-04T00:00:00Z",
    }
    retired = {original["file_hash"]: "2026-09-01T00:00:00Z"}
    write(latest, {
        **retry, "file_hash": "b" * 64, "status": "runtime_parsing_failure",
        "attempted_at": "2026-09-01T00:00:00Z", "retired_inventories": retired,
    })
    write(stable, {**original, "attempted_at": "2026-09-02T00:00:00Z"})

    def verify(keep):
        assert bool(fresh_packages(tmp_path)) == keep
        manifest = db.build_database(tmp_path, restore=False)
        history = db.read_json(tmp_path / "database" / manifest["snapshot"] / "history.json")
        item, = history.values()
        assert "last_observed_artifact" not in item["bundle"]
        memory.publish()
        rows, _ = memory.publication_records(memory.document(memory.active()))
        assert manifest["counts"]["patches"] == int(keep)
        assert sum(kind == "patch" for kind, _ in rows) == int(keep)
        assert sum(kind == "patch_package" for kind, _ in rows) == 2 * int(keep)
        assert bool(fresh_packages(tmp_path)) == keep

    verify(True)
    bound = {
        **retry, "retained_audit_file_hash": original["file_hash"],
        "retained_audit_list_hash": original["patch_list_hash"],
    }
    write(stable, bound)
    write(latest, {**retry, "retired_inventories": retired})
    verify(True)
    if runtime_timeout:
        write(stable, {
            **bound, "file_hash": original["file_hash"], "status": "runtime_timeout",
            "attempted_at": "2026-09-05T00:00:00Z",
        })
        verify(True)
        write(stable, {**bound, "attempted_at": "2026-09-06T00:00:00Z"})
    verify(True)
    # A later cutoff wins even if a download failed after it.
    retired[original["file_hash"]] = (
        "2026-09-05T12:00:00Z" if runtime_timeout else "2026-09-03T00:00:00Z"
    )
    write(latest, {
        **retry, "retired_inventories": retired, "attempted_at": "2026-09-06T00:00:00Z",
    })
    verify(False)


@pytest.mark.parametrize("stamp", [None, "2026-09-01T00:00:00Z"])
def test_conflicting_retirements_require_new_evidence(tmp_path, stamp):
    from test_generate_database import snapshot, write

    folder = fixture(tmp_path)
    for name, owner, other in [("latest", "a", "b"), ("stable", "b", "a")]:
        proof = folder / f"demo-{name}-extraction.json"
        write(proof, {
            **db.read_json(proof), "file_hash": owner * 64, "attempted_at": stamp,
            "retired_inventories": {other * 64: stamp},
        })
    _, (bundle,) = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    assert bundle["metadata_status"] == "missing" and bundle["need_patches_update"]
    assert bundle["file_hash"] is None and not bundle["patch_count"]
    latest = folder / "demo-latest-extraction.json"
    write(latest, {**db.read_json(latest), "attempted_at": "2026-09-02T00:00:00Z"})
    _, (observed,) = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    assert observed["metadata_status"] == "verified" and observed["id"] == bundle["id"]


@pytest.mark.parametrize("retire_current", [False, True])
def test_older_cutoff_does_not_retire_a_verified_replacement(tmp_path, monkeypatch, retire_current):
    from test_generate_database import write

    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    folder = tmp_path / "internal/cache/bundles/demo-patch-bundles"
    retired = {"a" * 64: "2026-09-01T00:00:00Z"}
    for proof in folder.glob("*-extraction.json"):
        write(proof, {
            **db.read_json(proof), "file_hash": "b" * 64, "retired_inventories": retired,
            "attempted_at": "2026-09-02T00:00:00Z",
        })
    db.build_database(tmp_path, restore=False)
    memory.publish()
    if retire_current:
        retired["b" * 64] = "2026-09-03T00:00:00Z"
    for proof in folder.glob("*-extraction.json"):
        proof.with_name(proof.name.replace("-extraction", "-patches-list")).unlink()
        write(proof, {
            **db.read_json(proof), "status": "artifact_unavailable", "file_hash": None,
            "runtime": None, "patch_list_hash": None, "retired_inventories": retired,
            "attempted_at": "2026-09-04T00:00:00Z",
        })
    for _ in range(2):
        db.build_database(tmp_path, restore=False)
        memory.publish()
        rows, _ = memory.publication_records(memory.document(memory.active()))
        assert sum(kind == "patch" for kind, _ in rows) == int(not retire_current)
        assert sum(kind == "patch_package" for kind, _ in rows) == 2 * int(not retire_current)


@pytest.mark.parametrize("new_checksum", [False, True])
def test_rejected_download_uses_the_published_checksum(tmp_path, monkeypatch, new_checksum):
    from test_generate_database import write

    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    folder = tmp_path / "internal/cache/bundles/demo-patch-bundles"
    checksum = "sha256:" + "a" * 64
    for raw in folder.glob("*-patches-bundle.json"):
        write(raw, {**db.read_json(raw), "provider_digest": checksum})
    db.build_database(tmp_path, restore=False)
    memory.publish()
    original = memory.read_records(memory.document(memory.active()))
    previous, = (row for row in original if row["kind"] == "bundle")
    assert previous["data"]["metadata_status"] == "verified"

    if new_checksum:
        checksum = "sha256:" + "b" * 64
    for raw in folder.glob("*-patches-bundle.json"):
        write(raw, {**db.read_json(raw), "provider_digest": checksum})
        proof = raw.with_name(raw.name.replace("-patches-bundle", "-extraction"))
        write(proof, {
            **db.read_json(proof),
            "status": "artifact_digest_mismatch",
            "provider_digest": checksum,
            "file_hash": "c" * 64,
            "patch_list_hash": None,
            "attempted_at": "2026-02-01T00:00:00Z",
        })
        raw.with_name(raw.name.replace("-patches-bundle", "-patches-list")).unlink()

    db.build_database(tmp_path, restore=False)
    memory.publish()
    rows = memory.read_records(memory.document(memory.active()))
    current, = (row for row in rows if row["kind"] == "bundle")
    assert current["key"] == previous["key"]
    assert current["data"]["file_hash"] == (None if new_checksum else "a" * 64)
    patches = [row["data"]["name"] for row in rows if row["kind"] == "patch"]
    assert patches == ([] if new_checksum else ["Hide ads"])


@pytest.mark.parametrize("change", ["hash", "family", "provider_digest", "opaque_digest", "url"])
def test_failed_replacement_cannot_inherit_previous_patches(tmp_path, monkeypatch, change):
    from test_generate_database import write

    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    folder = tmp_path / "internal/cache/bundles/demo-patch-bundles"
    for path in folder.glob("*-patches-list.json"):
        payload = db.read_json(path)
        payload["patches"].append({"name": "Old patch", "compatiblePackages": {"com.old": None}})
        write(path, payload)
        proof = path.with_name(path.name.replace("-patches-list", "-extraction"))
        status = {**db.read_json(proof), "patch_list_hash": db.digest(path.read_bytes())}
        if change == "opaque_digest":
            raw_path = path.with_name(path.name.replace("-patches-list", "-patches-bundle"))
            write(raw_path, {**db.read_json(raw_path), "provider_digest": "revision-one"})
            status["provider_digest"] = "revision-one"
        write(proof, status)
    db.build_database(tmp_path, restore=False)
    memory.publish()
    original = memory.document(memory.active())
    bundle_id, = (row["key"] for row in memory.read_records(original) if row["kind"] == "bundle")

    for path in folder.glob("*-patches-list.json"):
        raw_path = path.with_name(path.name.replace("-patches-list", "-patches-bundle"))
        raw = db.read_json(raw_path)
        proof = path.with_name(path.name.replace("-patches-list", "-extraction"))
        status = {**db.read_json(proof), "status": "runtime_parsing_failure"}
        if change == "hash":
            status["file_hash"] = "b" * 64
        elif change == "family":
            raw["bundle_type"] = status["bundle_type"] = "Morphe:V1"
        elif change == "provider_digest":
            raw["provider_digest"] = "sha256:" + "b" * 64
            status.pop("file_hash")
        elif change == "opaque_digest":
            # The extraction record still describes the previous provider revision.
            raw["provider_digest"] = "revision-two"
        else:
            raw["download_url"] = status["download_url"] = "https://example.test/replacement.rvp"
            status.pop("file_hash")
        write(raw_path, raw)
        write(proof, status)
        payload = db.read_json(path)
        payload["patches"] = [{"name": "Hide ads", "compatiblePackages": {"com.video": ["2.0"]}}]
        write(path, payload)

    db.build_database(tmp_path, restore=False)
    memory.publish()
    rows = memory.read_records(memory.document(memory.active()))
    bundle, = (item for item in rows if item["kind"] == "bundle")
    assert bundle["key"] == bundle_id
    assert bundle["data"]["metadata_status"] == "unverified"
    patches = [item["data"] for item in rows if item["kind"] == "patch"]
    assert [(patch["name"], patch["metadata_status"]) for patch in patches] == [
        ("Hide ads", "unverified")
    ]
    packages = [item["data"] for item in rows if item["kind"] == "package"]
    assert [(package["name"], package["version"]) for package in packages] == [("com.video", "2.0")]
    assert any(row["data"]["name"] == "Old patch" for row in memory.read_records(original)
               if row["kind"] == "patch")


@pytest.mark.parametrize("change", ["replacement", "family", "empty", "fallback"])
def test_verified_inventory_removes_superseded_d1_patches(tmp_path, monkeypatch, change):
    empty = change == "empty"
    from test_generate_database import write

    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    folder = tmp_path / "internal/cache/bundles/demo-patch-bundles"
    for initial in (True, False):
        for channel in ("latest", "stable"):
            path = folder / f"demo-{channel}-patches-list.json"
            payload = db.read_json(path)
            if initial:
                payload["patches"].append({
                    "name": "Removed patch", "compatiblePackages": {"com.removed": None},
                })
            else:
                payload["patches"] = [] if empty else payload["patches"][:1]
            write(path, payload)
            proof = folder / f"demo-{channel}-extraction.json"
            status = db.read_json(proof)
            if change == "fallback":
                status["status"] = "runtime_parsing_failure" if initial else "verified"
            elif not initial and change == "family":
                raw = folder / f"demo-{channel}-patches-bundle.json"
                write(raw, {**db.read_json(raw), "bundle_type": "Morphe:V1"})
                status.update(bundle_type="Morphe:V1", runtime="app.morphe:patcher:1.0")
            elif not initial and not empty:
                status["file_hash"] = "b" * 64
            status.update(patch_list_hash=db.digest(path.read_bytes()),
                          completeness_version=2 if empty else 0)
            write(proof, status)
        db.build_database(tmp_path, restore=False)
        memory.publish()
        rows = memory.read_records(memory.document(memory.active()))
        bundle, = (row for row in rows if row["kind"] == "bundle")
        patches = [row["data"] for row in rows if row["kind"] == "patch"]
        if initial:
            original = bundle["key"]
            assert {row["name"] for row in patches} == {"Hide ads", "Removed patch"}
        else:
            assert bundle["key"] == original
            assert bundle["data"]["metadata_status"] == "verified"
            assert bundle["data"]["patch_count"] == len(patches)
            assert [row["name"] for row in patches] == ([] if empty else ["Hide ads"])
            if change == "family":
                release_row, = (row["data"] for row in rows if row["kind"] == "history_release")
                assert release_row["bundle_types"] == ["Morphe:V1"]
                assert release_row["runtimes"] == ["app.morphe:patcher:1.0"]
            assert all(row["data"]["name"] != "com.removed" for row in rows
                       if row["kind"] == "package")
            memory.verify_database(memory.active()["seq"], memory.document(memory.active()))


@pytest.mark.parametrize(
    "family,completeness", [("ReVanced:v22", 0), ("Reseam", 1), ("Morphe:V1", 4)]
)
def test_verified_repair_replaces_obsolete_compatibility_relationships(
    tmp_path, monkeypatch, family, completeness
):
    from test_generate_database import write

    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    folder = tmp_path / "internal/cache/bundles/demo-patch-bundles"
    for channel in ("latest", "stable"):
        raw_path = folder / f"demo-{channel}-patches-bundle.json"
        raw = db.read_json(raw_path)
        raw["bundle_type"] = family
        write(raw_path, raw)
        status_path = folder / f"demo-{channel}-extraction.json"
        status = db.read_json(status_path)
        status["completeness_version"] = completeness
        write(status_path, status)
    db.build_database(tmp_path, restore=False)
    memory.publish()
    for channel in ("latest", "stable"):
        patch_path = folder / f"demo-{channel}-patches-list.json"
        payload = db.read_json(patch_path)
        payload["patches"][0]["compatiblePackages"] = {"com.video": ["1.0"]}
        write(patch_path, payload)
        status_path = folder / f"demo-{channel}-extraction.json"
        status = db.read_json(status_path)
        status.update(
            patch_list_hash=db.digest(patch_path.read_bytes()), completeness_version=completeness
        )
        write(status_path, status)
    db.build_database(tmp_path, restore=False)
    memory.publish()
    records = memory.read_records(memory.document(memory.active()))
    packages = [item["data"] for item in records if item["kind"] == "package"]
    assert [(row["name"], row["version"]) for row in packages] == [("com.video", "1.0")]
    associations = [item["data"] for item in records if item["kind"] == "patch_package"]
    assert len(associations) == 1
    memory.verify_database(memory.active()["seq"], memory.document(memory.active()))


def test_reseam_internal_patches_are_superseded_and_never_retained(tmp_path, monkeypatch):
    from test_generate_database import write

    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    folder = tmp_path / "internal/cache/bundles/demo-patch-bundles"
    for channel in ("latest", "stable"):
        raw_path = folder / f"demo-{channel}-patches-bundle.json"
        raw = db.read_json(raw_path)
        raw["bundle_type"] = "Reseam"
        write(raw_path, raw)
        status_path = folder / f"demo-{channel}-extraction.json"
        status = db.read_json(status_path)
        status["completeness_version"] = 1
        write(status_path, status)
    db.build_database(tmp_path, restore=False)
    memory.publish()

    bundles = memory.sql("SELECT record_key FROM catalog_records WHERE kind='bundle'")
    bundle_id = bundles[0]["record_key"]
    internal_row = {
        "kind": "patch",
        "key": f"{bundle_id}:internal",
        "data": {
            "id": f"{bundle_id}:internal",
            "bundle_id": bundle_id,
            "name": "internal.patch",
            "hidden": True,
        },
    }
    memory.sql(
        "INSERT INTO catalog_records(kind, record_key, from_seq, to_seq, data, content_hash) "
        "VALUES('patch', ?, 1, NULL, ?, 'digest')",
        [
            internal_row["key"],
            json.dumps(internal_row["data"]),
        ],
    )
    first_gen = memory.active()["generation"]
    original_iter_records = memory.iter_records

    def mock_iter_records(doc):
        yield from original_iter_records(doc)
        if doc["manifest"]["generation"] == first_gen:
            yield internal_row

    monkeypatch.setattr(memory, "iter_records", mock_iter_records)
    archive(tmp_path, [release(1, body="New release notes")])
    memory.publish()
    records = memory.read_records(memory.document(memory.active()))
    patch_keys = [item["key"] for item in records if item["kind"] == "patch"]
    assert f"{bundle_id}:internal" not in patch_keys
    d1_patches = memory.sql(
        "SELECT record_key, data FROM catalog_records WHERE kind='patch' AND to_seq IS NULL"
    )
    assert all("internal.patch" not in row["data"] for row in d1_patches)

