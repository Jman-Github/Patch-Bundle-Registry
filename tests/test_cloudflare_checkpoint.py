import gzip
import hashlib
import io
import json
import tarfile
from pathlib import Path

import pytest
from test_cloudflare_catalog import MemoryCloud

from scripts import cloudflare_catalog as cloud
from scripts import cloudflare_checkpoint as checkpoint
from scripts import history_files
from scripts.release_history import save_history


def setup(root, monkeypatch):
    memory = MemoryCloud(root)
    monkeypatch.setattr(cloud, "ROOT", root)
    folder = root / "internal/cache"
    folder.mkdir(parents=True)
    (folder / "one.json").write_text('{"one":1}')
    (folder / "two.json").write_text('{"two":2}')
    return memory, folder


def test_checkpoint_rejects_wrong_upload_digest(tmp_path, monkeypatch):
    memory, folder = setup(tmp_path, monkeypatch)
    memory.checkpoint()
    previous = memory.objects[checkpoint.MANIFEST_KEY]
    (folder / "one.json").write_text("{}")
    monkeypatch.setattr(checkpoint.BlobCache, "_upload_hashed", lambda *args: "f" * 64)
    with pytest.raises(ValueError, match="Checkpoint upload digest mismatch"):
        memory.checkpoint()
    assert memory.objects[checkpoint.MANIFEST_KEY] == previous


def test_checkpoint_hashes_emitted_bytes_without_digest_pass(tmp_path, monkeypatch):
    memory, folder = setup(tmp_path, monkeypatch)
    for index in range(20):
        (folder / f"{index}.json").write_bytes('{"x":"é🌐"}\n'.encode())
    groups = {}
    for path in folder.glob("*.json"):
        name = path.relative_to(tmp_path).as_posix()
        groups.setdefault(checkpoint.bucket(name), {})[name] = path.read_bytes().decode()
    monkeypatch.setattr(hashlib, "file_digest", lambda *args: pytest.fail("second digest pass"))
    memory.checkpoint()
    manifest = json.loads(memory.objects[checkpoint.MANIFEST_KEY])
    for group, data in groups.items():
        raw = checkpoint.encode(data)
        digest = hashlib.sha256(raw).hexdigest()
        assert manifest["blocks"][group] == digest
        assert gzip.decompress(memory.objects[checkpoint.PREFIX + digest + ".json.gz"]) == raw
    memory.checkpoint()


def test_checkpoint_rejects_changed_block_before_upload(tmp_path, monkeypatch):
    memory, folder = setup(tmp_path, monkeypatch)
    memory.checkpoint()
    original = memory.objects.copy()
    (folder / "one.json").write_text("{}")
    read = Path.read_bytes

    def tamper(path):
        return b"{}" if path.parent.parent.name.startswith("checkpoint-blocks-") else read(path)

    monkeypatch.setattr(Path, "read_bytes", tamper)
    with pytest.raises(ValueError, match="Checkpoint block changed"):
        memory.checkpoint()
    assert memory.objects == original


def test_incremental_checkpoint_uploads_only_changed_content_and_complete_manifest(
    tmp_path, monkeypatch
):
    memory, folder = setup(tmp_path, monkeypatch)
    writes = []
    put = memory.put
    memory.put = lambda key, body: (writes.append(key), put(key, body))[-1]
    memory.checkpoint()
    assert 2 <= len(writes) <= 3
    writes.clear()
    memory.checkpoint()
    assert writes == []
    (folder / "one.json").write_text('{"one":3}')
    (folder / "two.json").unlink()
    memory.checkpoint()
    assert len(writes) == 2
    manifest = json.loads(memory.objects[checkpoint.MANIFEST_KEY])
    assert set(manifest["files"]) == {"internal/cache/one.json"}
    (folder / "one.json").write_text("{}")
    memory.restore_checkpoint()
    assert json.loads((folder / "one.json").read_bytes()) == {"one": 3}


@pytest.mark.parametrize("rename", [False, True])
def test_successive_checkpoints_keep_the_first_numbered_release(tmp_path, monkeypatch, rename):
    from test_cloudflare_catalog import archive, db, fixture, release

    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    fixture(tmp_path)
    path = tmp_path / "internal/cache/history/archive.json"
    original, = archive(tmp_path, [release(1, id=None)])["releases"].values()
    db.build_database(tmp_path)
    memory.publish()
    document = memory.document(memory.active())

    def interrupt(page):
        pending = archive(tmp_path, page)["releases"]
        memory.checkpoint()
        memory.download_catalog(document, refresh_inputs=True)
        memory.restore_checkpoint()
        restored = json.loads(path.read_bytes())["releases"]
        assert restored == pending
        return restored

    first = interrupt([release(1)])
    assert first[original["id"]]["upstream_id"] == "1"
    if rename:
        interrupt([release(1, tag_name="renamed")])
    current = release(2, tag_name="v1")
    restored = interrupt([current])
    assert restored[original["id"]]["availability"] == "unavailable"
    assert {row["upstream_id"] for row in restored.values()} == {"1", "2"}
    assert archive(tmp_path, [current])["releases"] == restored


def test_interrupted_upload_does_not_replace_complete_checkpoint(tmp_path, monkeypatch):
    memory, folder = setup(tmp_path, monkeypatch)
    memory.checkpoint()
    before = memory.objects[checkpoint.MANIFEST_KEY]
    (folder / "one.json").write_text('{"new":1}')
    put = memory.put

    def fail(key, body):
        if key.startswith(checkpoint.PREFIX):
            raise RuntimeError("Interrupted checkpoint")
        put(key, body)

    memory.put = fail
    with pytest.raises(RuntimeError, match="Interrupted"):
        memory.checkpoint()
    assert memory.objects[checkpoint.MANIFEST_KEY] == before
    memory.put = put
    memory.restore_checkpoint()
    assert json.loads((folder / "one.json").read_bytes()) == {"one": 1}


@pytest.mark.parametrize("capture_interrupted", [False, True])
def test_checkpoint_restore_uses_the_history_update_it_captured(
    tmp_path, monkeypatch, capture_interrupted
):
    memory, folder = setup(tmp_path, monkeypatch)
    source = "https://github.com/owner/demo"
    inventory = {"demo": {"patches": source}}
    config = tmp_path / "config/sources.json"
    config.parent.mkdir()
    config.write_text(json.dumps(inventory), encoding="utf-8")

    def release(version):
        return {
            "tag_name": version,
            "assets": [{"browser_download_url": f"{source}/{version}.rvp"}],
        }

    save_history(tmp_path, inventory, {source: [release("v1")]})
    memory.checkpoint()
    atomic_write = history_files.atomic_write

    def interrupt(path, data):
        atomic_write(path, data)
        if path.name == "releases.json":
            raise InterruptedError

    with monkeypatch.context() as scoped:
        scoped.setattr(history_files, "atomic_write", interrupt)
        with pytest.raises(InterruptedError):
            save_history(tmp_path, inventory, {source: [release("v2")]})

    journal = folder / "history" / history_files.HISTORY_INDEX_UPDATE
    if capture_interrupted:
        memory.checkpoint()
        journal.unlink()
    memory.restore_checkpoint()

    version = "v2" if capture_interrupted else "v1"
    assert not journal.exists()
    assert history_files.read_index(folder / "history/releases.json") == {source: {version: False}}
    registry = history_files.read_index(folder / "history/sources.json")
    raw, = (tmp_path / row["cache_path"] for row in registry.values())
    assert json.loads(raw.read_bytes())["version"] == version


@pytest.mark.parametrize(("name", "invalid"), [
    ("releases.json", '{"repo":{"v1":0}}'),
    ("sources.json", '{"repo":{"patches":"url"}}'),
    ("releases.json", '{"repo":{},"repo":{}}'),
    ("pending-indexes.json", '{"sources.json":{}}'),
    ("pending-indexes.json", '{"sources.json":{},"releases.json":{"repo":{"v1":null}}}'),
])
def test_invalid_history_cannot_replace_checkpoint(tmp_path, monkeypatch, name, invalid):
    memory, folder = setup(tmp_path, monkeypatch)
    history = folder / "history"
    history.mkdir()
    (history / "releases.json").write_text('{"repo":{"v1":false}}')
    memory.checkpoint()
    original = memory.objects.copy()
    (history / name).write_text(invalid)
    with pytest.raises(ValueError):
        memory.checkpoint()
    assert memory.objects == original


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16", "utf-32-le"])
@pytest.mark.parametrize("pending", [False, True], ids=["index", "journal"])
def test_checkpoint_round_trips_history_encodings(tmp_path, monkeypatch, encoding, pending):
    memory, folder = setup(tmp_path, monkeypatch)
    history = folder / "history"
    history.mkdir()
    releases = {"repo": {"v1": False}}
    name = history_files.HISTORY_INDEX_UPDATE if pending else "releases.json"
    value = {"sources.json": {}, "releases.json": releases} if pending else releases
    path = history / name
    original = json.dumps(value, indent=4).encode(encoding)
    path.write_bytes(original)

    memory.checkpoint()
    assert path.read_bytes() == original
    manifest = json.loads(memory.objects[checkpoint.MANIFEST_KEY])
    payloads = checkpoint.payloads(memory, tmp_path, manifest)
    captured = payloads[path.relative_to(tmp_path).as_posix()]
    assert json.loads(captured.decode("utf-8")) == value
    if encoding == "utf-8":
        assert captured == original
    path.unlink()
    memory.restore_checkpoint()
    assert history_files.read_index(history / "releases.json") == releases


def test_checkpoint_can_capture_pending_history_with_a_damaged_old_index(tmp_path, monkeypatch):
    memory, folder = setup(tmp_path, monkeypatch)
    history = folder / "history"
    history.mkdir()
    observations = {"repo": {"v1": False}}
    journal = history / history_files.HISTORY_INDEX_UPDATE
    journal.write_text(json.dumps({"sources.json": {}, "releases.json": observations}))
    (history / "releases.json").write_bytes(b"{")

    memory.checkpoint()
    journal.unlink()
    memory.restore_checkpoint()

    assert history_files.read_index(history / "releases.json") == observations
    assert history_files.read_index(history / "sources.json") == {}


def test_checkpoint_preserves_remote_index_when_only_local_backup_survives(tmp_path, monkeypatch):
    memory, folder = setup(tmp_path, monkeypatch)
    index = folder / "history/releases.json"
    observations = {"repo": {"v1": False}}
    history_files.write_index(index, observations)
    memory.checkpoint()
    original = memory.objects.copy()
    index.unlink()
    with pytest.raises(ValueError, match=r"releases\.json"):
        memory.checkpoint()
    assert memory.objects == original
    assert history_files.read_index(index) == observations
    memory.checkpoint()
    assert memory.objects == original


@pytest.mark.parametrize("pending", [False, True], ids=["committed", "pending"])
def test_checkpoint_preserves_last_remote_history_after_local_index_loss(
    tmp_path, monkeypatch, pending
):
    memory, folder = setup(tmp_path, monkeypatch)
    history = folder / "history"
    history.mkdir()
    observations = {"repo": {"v1": False}}
    if pending:
        journal = history / history_files.HISTORY_INDEX_UPDATE
        journal.write_text(json.dumps({"releases.json": observations, "sources.json": {}}))
        memory.checkpoint()
        journal.unlink()
    else:
        index = history / "releases.json"
        history_files.write_index(index, observations)
        memory.checkpoint()
        index.unlink()
        index.with_suffix(".json.gz").unlink()
    original = memory.objects.copy()
    with pytest.raises(ValueError, match="Missing checkpoint history index"):
        memory.checkpoint()
    assert memory.objects == original
    memory.restore_checkpoint()
    assert history_files.read_index(history / "releases.json") == observations
    # A successful discovery can still replace the old inventory with an empty one.
    history_files.write_history_indexes(history, {}, {})
    memory.checkpoint()
    memory.restore_checkpoint()
    assert history_files.read_index(history / "releases.json") == {}


@pytest.mark.parametrize("remote_pending", [False, True])
def test_interrupted_checkpoint_restore_recovers_both_indexes(
    tmp_path, monkeypatch, remote_pending
):
    memory, folder = setup(tmp_path, monkeypatch)
    history = folder / "history"
    source = "https://github.com/owner/demo"
    registry = {"demo": {
        "patches": source,
        "cache_path": "internal/cache/history/demo-patch-bundles/demo-patches-bundle.json",
    }}
    observations = {source: {"v2": True}}
    journal = history / history_files.HISTORY_INDEX_UPDATE
    history_files.write_history_indexes(history, registry, observations)
    if remote_pending:
        journal.write_text(json.dumps({"sources.json": registry, "releases.json": observations}))
    memory.checkpoint()
    journal.unlink(missing_ok=True)
    history_files.write_history_indexes(history, {}, {source: {"v1": False}})

    write = history_files.atomic_write

    def interrupt(path, data):
        write(path, data)
        if path.name in history_files.HISTORY_INDEX_NAMES:
            raise InterruptedError

    with monkeypatch.context() as scoped:
        scoped.setattr(history_files, "atomic_write", interrupt)
        with pytest.raises(InterruptedError):
            memory.restore_checkpoint()

    assert history_files.read_index(history / "releases.json") == observations
    assert history_files.read_index(history / "sources.json") == registry
    assert not journal.exists()


def test_partial_checkpoint_preserves_the_other_pending_history_index(tmp_path, monkeypatch):
    memory, folder = setup(tmp_path, monkeypatch)
    history = folder / "history"
    registry = history / "sources.json"
    observations = history / "releases.json"
    history_files.write_index(registry, {})
    memory.checkpoint()

    pending = {
        "sources.json": {"demo": {
            "patches": "https://github.com/owner/demo",
            "cache_path": "internal/cache/history/demo-patch-bundles/demo-patches-bundle.json",
        }},
        "releases.json": {"repo": {"v2": True}},
    }
    (history / history_files.HISTORY_INDEX_UPDATE).write_text(json.dumps(pending))
    memory.restore_checkpoint()

    assert history_files.read_index(observations) == pending["releases.json"]
    assert history_files.read_index(registry) == {}
    registry.unlink()
    assert history_files.read_index(registry) == {}
    assert registry.is_file()


@pytest.mark.parametrize("damaged_local", [False, True])
def test_checkpoint_can_restore_first_index_write_from_pending_update(
    tmp_path, monkeypatch, damaged_local
):
    memory, folder = setup(tmp_path, monkeypatch)
    history = folder / "history"
    observations = {"repo": {"v1": False}}
    atomic_write = history_files.atomic_write

    def interrupt(path, data):
        atomic_write(path, data)
        if path.name == "releases.json.gz":
            raise InterruptedError

    with monkeypatch.context() as scoped:
        scoped.setattr(history_files, "atomic_write", interrupt)
        with pytest.raises(InterruptedError):
            history_files.write_history_indexes(history, {}, observations)
    memory.checkpoint()
    (history / "releases.json.gz").unlink()
    (history / history_files.HISTORY_INDEX_UPDATE).unlink()
    if damaged_local:
        # A journal-only checkpoint also needs to recover an existing damaged workspace.
        (history / "releases.json").write_bytes(b"{")
        (history / "sources.json.gz").write_bytes(b"truncated")
    memory.restore_checkpoint()
    assert history_files.read_index(history / "releases.json") == observations
    assert history_files.read_index(history / "sources.json") == {}
    for name in history_files.HISTORY_INDEX_NAMES:
        index = history / name
        assert gzip.decompress(index.with_suffix(".json.gz").read_bytes()) == index.read_bytes()
    assert not (history / history_files.HISTORY_INDEX_UPDATE).exists()


@pytest.mark.parametrize("legacy", [False, True])
def test_restore_validates_history_before_writing_files(tmp_path, monkeypatch, legacy):
    memory, folder = setup(tmp_path, monkeypatch)
    entries = {
        "internal/cache/one.json": b'{"changed":true}',
        "internal/cache/history/releases.json": b'{"repo":{"v1":"false"}}',
    }
    if legacy:
        output = io.BytesIO()
        with tarfile.open(fileobj=output, mode="w:gz") as archive:
            for name, body in entries.items():
                entry = tarfile.TarInfo(name)
                entry.size = len(body)
                archive.addfile(entry, io.BytesIO(body))
        memory.objects[checkpoint.LEGACY_KEY] = output.getvalue()
    else:
        install_block_checkpoint(memory, entries, 3)
    with pytest.raises(ValueError):
        memory.restore_checkpoint()
    assert (folder / "one.json").read_text() == '{"one":1}'
    assert not (folder / "history/releases.json").exists()


def test_checkpoint_rejects_history_index_updates_during_capture(tmp_path, monkeypatch):
    memory, folder = setup(tmp_path, monkeypatch)
    memory.checkpoint()
    original = memory.objects.copy()
    read_bytes = Path.read_bytes
    releases = folder / "history/releases.json"

    def read_and_update(path):
        data = read_bytes(path)
        if path == folder / "one.json":
            releases.parent.mkdir()
            releases.write_text("{}", encoding="utf-8")
        return data

    monkeypatch.setattr(Path, "read_bytes", read_and_update)
    with pytest.raises(RuntimeError, match="History indexes changed"):
        memory.checkpoint()
    assert memory.objects == original


def test_corrupt_incremental_object_leaves_local_state_unchanged(tmp_path, monkeypatch):
    memory, folder = setup(tmp_path, monkeypatch)
    memory.checkpoint()
    manifest = json.loads(memory.objects[checkpoint.MANIFEST_KEY])
    digest = manifest["blocks"][checkpoint.bucket("internal/cache/one.json")]
    memory.objects[checkpoint.PREFIX + digest + ".json.gz"] = gzip.compress(b'{"corrupt":true}')
    memory.transfers().path(digest).unlink(missing_ok=True)
    (folder / "one.json").write_text('{"local":true}')
    with pytest.raises(ValueError, match="integrity"):
        memory.restore_checkpoint()
    assert json.loads((folder / "one.json").read_bytes()) == {"local": True}


@pytest.mark.parametrize("name", ["../escape.json", "/escape.json", "config/sources.json",
                                  "internal/cache/../escape.json", "internal\\cache\\bad.json"])
def test_unsafe_incremental_manifest_is_rejected_before_writes(tmp_path, monkeypatch, name):
    memory, folder = setup(tmp_path, monkeypatch)
    memory.objects[checkpoint.MANIFEST_KEY] = json.dumps({
        "format_version": 2, "files": {name: "a" * 64}, "blocks": {}
    }).encode()
    with pytest.raises(ValueError, match="Unsafe"):
        memory.restore_checkpoint()
    assert (folder / "one.json").read_text() == '{"one":1}'


def test_legacy_checkpoint_still_restores_when_new_manifest_is_absent(tmp_path, monkeypatch):
    memory, folder = setup(tmp_path, monkeypatch)
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as archive:
        body = b'{"legacy":true}'
        entry = tarfile.TarInfo("internal/cache/legacy.json")
        entry.size = len(body)
        archive.addfile(entry, io.BytesIO(body))
    memory.objects[checkpoint.LEGACY_KEY] = output.getvalue()
    memory.restore_checkpoint()
    assert json.loads((folder / "legacy.json").read_bytes()) == {"legacy": True}


@pytest.mark.parametrize("remote_name", ["releases.json", history_files.HISTORY_INDEX_UPDATE])
def test_legacy_migration_preserves_the_only_copy_of_history(tmp_path, monkeypatch, remote_name):
    memory, folder = setup(tmp_path, monkeypatch)
    observations = {"repo": {"v1": False}}
    value = observations if remote_name == "releases.json" else {
        "sources.json": {}, "releases.json": observations,
    }
    body = json.dumps(value).encode()
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as archive:
        member = tarfile.TarInfo(f"internal/cache/history/{remote_name}")
        member.size = len(body)
        archive.addfile(member, io.BytesIO(body))
    memory.objects[checkpoint.LEGACY_KEY] = output.getvalue()
    previous = memory.objects.copy()
    with pytest.raises(ValueError, match="Missing checkpoint history index"):
        memory.checkpoint()
    assert memory.objects == previous
    memory.restore_checkpoint()
    memory.checkpoint()
    assert checkpoint.LEGACY_KEY not in memory.objects
    assert history_files.read_index(folder / "history/releases.json") == observations


def test_partial_restore_checks_local_journal_before_replacing_bundle_files(tmp_path, monkeypatch):
    memory, folder = setup(tmp_path, monkeypatch)
    history = folder / "history"
    history_files.write_index(history / "releases.json", {})
    memory.checkpoint()
    (folder / "one.json").write_text('{"local":true}')
    (history / history_files.HISTORY_INDEX_UPDATE).write_bytes(b"{")

    with pytest.raises(ValueError):
        memory.restore_checkpoint()
    assert json.loads((folder / "one.json").read_bytes()) == {"local": True}


def test_failed_manifest_commit_preserves_previous_checkpoint(tmp_path, monkeypatch):
    memory, folder = setup(tmp_path, monkeypatch)
    memory.checkpoint()
    previous = memory.objects[checkpoint.MANIFEST_KEY]
    (folder / "one.json").write_text('{"changed":true}')
    put = memory.put

    def fail(key, body):
        if key == checkpoint.MANIFEST_KEY:
            raise RuntimeError("Manifest commit failed")
        put(key, body)

    memory.put = fail
    with pytest.raises(RuntimeError, match="commit"):
        memory.checkpoint()
    assert memory.objects[checkpoint.MANIFEST_KEY] == previous


def test_checkpoint_blocks_bound_remote_reads_and_reuse_the_existing_object_cache(
    tmp_path, monkeypatch
):
    memory, folder = setup(tmp_path, monkeypatch)
    for index in range(128):
        (folder / f"entry-{index}.json").write_text(json.dumps({"value": index}))
    memory.checkpoint()
    manifest = json.loads(memory.objects[checkpoint.MANIFEST_KEY])
    assert len(manifest["blocks"]) <= 144
    assert len(manifest["files"]) == 130
    reads = []
    get = memory.get
    memory.get = lambda key: (reads.append(key), get(key))[-1]
    memory.restore_checkpoint()
    assert reads == [checkpoint.MANIFEST_KEY]
    assert json.loads((folder / "entry-127.json").read_bytes()) == {"value": 127}


def test_checkpoint_cleanup_evicts_removed_blocks_from_the_local_cache(tmp_path, monkeypatch):
    memory, folder = setup(tmp_path, monkeypatch)
    memory.checkpoint()
    previous = checkpoint.document(memory, tmp_path)
    (folder / "one.json").write_text('{"new":true}')
    memory.checkpoint()
    current = checkpoint.retained_keys(memory, tmp_path)
    removed = {
        checkpoint.PREFIX + digest + ".json.gz" for digest in previous["blocks"].values()
    } - current
    assert removed
    for key in removed:
        digest = key[len(checkpoint.PREFIX):-len(".json.gz")]
        assert key not in memory.objects
        assert not memory.transfers().path(digest).exists()
    assert checkpoint.payloads(memory, tmp_path, checkpoint.document(memory, tmp_path))


def install_block_checkpoint(memory, entries, version):
    files, groups = {}, {}
    for name, body in entries.items():
        files[name] = hashlib.sha256(body).hexdigest()
        groups.setdefault(checkpoint.bucket(name, version), {})[name] = body.decode()
    blocks = {}
    for group, entries in groups.items():
        body = checkpoint.encode(entries)
        digest = hashlib.sha256(body).hexdigest()
        blocks[group] = digest
        memory.objects[checkpoint.PREFIX + digest + ".json.gz"] = gzip.compress(body)
    memory.objects[checkpoint.MANIFEST_KEY] = checkpoint.encode(
        {"format_version": version, "files": files, "blocks": blocks}
    )


@pytest.mark.parametrize("checkpoint_format", ["tar", 2, 3])
def test_restore_normalizes_existing_history_checkpoints(tmp_path, monkeypatch, checkpoint_format):
    memory, folder = setup(tmp_path, monkeypatch)
    name = "internal/cache/history/releases.json"
    releases = {"repo": {"v1": True}}
    if checkpoint_format == "tar":
        body = json.dumps(releases).encode("utf-16")
        output = io.BytesIO()
        with tarfile.open(fileobj=output, mode="w:gz") as archive:
            entry = tarfile.TarInfo(name)
            entry.size = len(body)
            archive.addfile(entry, io.BytesIO(body))
        memory.objects[checkpoint.LEGACY_KEY] = output.getvalue()
    else:
        # Earlier text blocks could contain BOM-less UTF-16 data, including its NUL bytes.
        body = json.dumps(releases).encode("utf-16-le")
        install_block_checkpoint(memory, {name: body}, checkpoint_format)

    memory.restore_checkpoint()
    index = folder / "history/releases.json"
    assert json.loads(index.read_text(encoding="utf-8")) == releases
    assert gzip.decompress(index.with_suffix(".json.gz").read_bytes()) == index.read_bytes()


def test_v2_checkpoint_restores_and_migrates_without_losing_progress(tmp_path, monkeypatch):
    memory, folder = setup(tmp_path, monkeypatch)
    entries = {
        path.relative_to(tmp_path).as_posix(): path.read_bytes() for path in folder.glob("*.json")
    }
    install_block_checkpoint(memory, entries, 2)
    (folder / "one.json").write_text("{}")
    memory.restore_checkpoint()
    assert json.loads((folder / "one.json").read_bytes()) == {"one": 1}
    memory.checkpoint()
    assert checkpoint.document(memory, tmp_path)["format_version"] == 3
    assert checkpoint.payloads(memory, tmp_path, checkpoint.document(memory, tmp_path))
    assert set(memory.objects) == checkpoint.retained_keys(memory, tmp_path)


def test_mutable_proofs_do_not_rewrite_patch_lists_and_cleanup_bounds_storage(
    tmp_path, monkeypatch
):
    memory, folder = setup(tmp_path, monkeypatch)
    patches = folder / "history/demo-patches-list.json"
    patches.parent.mkdir()
    patches.write_text(json.dumps({"patches": [{"name": "Stable", "description": "x" * 100_000}]}))
    proof = folder / "history/demo-extraction.json"
    proof.write_text('{"attempted_at": "before"}')
    memory.checkpoint()
    first = checkpoint.document(memory, tmp_path)
    patch_group = checkpoint.bucket(patches.relative_to(tmp_path).as_posix())
    stable = first["blocks"][patch_group]
    writes = []
    put = memory.put
    memory.put = lambda key, body: (writes.append(key), put(key, body))[-1]
    for index in range(5):
        proof.write_text(json.dumps({"attempted_at": str(index)}))
        memory.checkpoint()
        assert checkpoint.document(memory, tmp_path)["blocks"][patch_group] == stable
        assert set(memory.objects) == checkpoint.retained_keys(memory, tmp_path)
    assert checkpoint.PREFIX + stable + ".json.gz" not in writes
    memory.restore_checkpoint()
    assert json.loads(proof.read_bytes()) == {"attempted_at": "4"}


@pytest.mark.parametrize("remote", ["same", "corrupt", "missing"])
def test_reverted_checkpoint_probes_deferred_block_before_put(
    tmp_path, monkeypatch, capsys, remote
):
    memory, folder = setup(tmp_path, monkeypatch)
    path = folder / "one.json"
    original = path.read_bytes()
    memory.checkpoint()
    first = checkpoint.document(memory, tmp_path)
    digest = first["blocks"][checkpoint.bucket("internal/cache/one.json")]
    key = checkpoint.PREFIX + digest + ".json.gz"
    path.write_text("{}")
    memory.checkpoint(cleanup_obsolete=False)
    assert not memory.transfers().path(digest).exists()
    if remote == "corrupt":
        memory.objects[key] = gzip.compress(b"different")
    elif remote == "missing":
        del memory.objects[key]
    reads, writes = [], []
    get, put = memory.get, memory.put
    memory.get = lambda name: (reads.append(name), get(name))[-1]
    memory.put = lambda name, body: (writes.append(name), put(name, body))[-1]
    path.write_bytes(original)
    capsys.readouterr()
    memory.checkpoint()
    uploaded = int(remote != "same")
    assert f"{uploaded} changed blocks uploaded" in capsys.readouterr().out
    assert key in reads
    assert writes == ([key] if remote != "same" else []) + [checkpoint.MANIFEST_KEY]
    assert checkpoint.document(memory, tmp_path) == first
    assert set(memory.objects) == checkpoint.retained_keys(memory, tmp_path)
    assert hashlib.sha256(gzip.decompress(memory.objects[key])).hexdigest() == digest


def test_intermediate_checkpoint_defers_listing_but_can_restore_latest_state(tmp_path, monkeypatch):
    memory, folder = setup(tmp_path, monkeypatch)
    memory.checkpoint()
    previous = checkpoint.document(memory, tmp_path)
    orphan = checkpoint.PREFIX + "f" * 64 + ".json.gz"
    memory.objects[orphan] = b"interrupted upload"
    (folder / "one.json").write_text('{"updated":true}')
    listing = memory.s3.get_paginator

    def unexpected_listing(*args, **kwargs):
        pytest.fail("Intermediate checkpoint listed the bucket")

    monkeypatch.setattr(memory.s3, "get_paginator", unexpected_listing)
    memory.checkpoint(cleanup_obsolete=False)
    memory.checkpoint(cleanup_obsolete=False)
    current = checkpoint.document(memory, tmp_path)
    obsolete = set(previous["blocks"].values()) - set(current["blocks"].values())
    assert obsolete
    for digest in obsolete:
        assert checkpoint.PREFIX + digest + ".json.gz" in memory.objects
        assert not memory.transfers().path(digest).exists()
    assert orphan in memory.objects
    (folder / "one.json").write_text("{}")
    memory.restore_checkpoint()
    assert json.loads((folder / "one.json").read_bytes()) == {"updated": True}

    monkeypatch.setattr(memory.s3, "get_paginator", listing)
    memory.checkpoint()
    assert orphan not in memory.objects


def test_orphan_cleanup_retries_without_touching_committed_checkpoint(tmp_path, monkeypatch):
    memory, folder = setup(tmp_path, monkeypatch)
    memory.checkpoint()
    orphan = checkpoint.PREFIX + "f" * 64 + ".json.gz"
    memory.objects[orphan] = b"unfinished upload"
    delete = memory.s3.delete_objects
    memory.s3.delete_objects = lambda **kwargs: {"Errors": [{"Key": orphan}]}
    with pytest.raises(RuntimeError, match="cleanup"):
        memory.checkpoint()
    memory.restore_checkpoint()
    assert json.loads((folder / "one.json").read_bytes()) == {"one": 1}
    memory.s3.delete_objects = delete
    memory.checkpoint()
    assert orphan not in memory.objects
