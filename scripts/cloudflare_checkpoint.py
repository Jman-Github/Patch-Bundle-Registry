"""Private incremental refresh checkpoints with complete atomic manifests."""

import gzip
import hashlib
import io
import json
import re
import tarfile
import tempfile
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

from scripts.catalog_reconciliation import rediscovered_releases
from scripts.cloudflare_storage import BlobCache
from scripts.history_files import (
    HISTORY_INDEX_NAMES,
    HISTORY_INDEX_UPDATE,
    finish_history_index_update,
    history_index_revision,
    parse_history_bytes,
    restore_history_documents,
)

MANIFEST_KEY = "checkpoints/latest.json"
LEGACY_KEY = "checkpoints/latest.tgz"
PREFIX = "checkpoints/objects/"
HISTORY_DOCUMENTS = {
    f"internal/cache/history/{name}" for name in (*HISTORY_INDEX_NAMES, HISTORY_INDEX_UPDATE)
}


def validate_payload(name, body):
    if name in HISTORY_DOCUMENTS:
        body, _ = parse_history_bytes(body, PurePosixPath(name))
    else:
        json.loads(body)
    return body


def missing(error, key):
    absent = isinstance(error, KeyError) and error.args == (key,)
    code = getattr(error, "response", {}).get("Error", {}).get("Code")
    return absent or code in ("NoSuchKey", "404")


@contextmanager
def legacy_archive(cloud):
    try:
        body = cloud.get(LEGACY_KEY)
    except Exception as error:
        if not missing(error, LEGACY_KEY):
            raise
        yield None
        return
    with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as archive:
        yield archive


def target(root, name):
    if not isinstance(name, str) or "\\" in name:
        raise ValueError("Unsafe checkpoint entry")
    relative = PurePosixPath(name)
    if relative.is_absolute() or ".." in relative.parts or relative.as_posix() != name:
        raise ValueError("Unsafe checkpoint entry")
    path = (root / name).resolve()
    if not path.is_relative_to(root.resolve()) or path.suffix != ".json" or not (
        path.is_relative_to((root / "internal/cache").resolve())
        or path in ((root / "database/ids.json").resolve(),
                    (root / "database/repository-metadata.json").resolve())
    ):
        raise ValueError("Unsafe checkpoint entry")
    return path


def bucket(name, version=3):
    number = int(hashlib.sha256(name.encode()).hexdigest()[:2], 16)
    if version == 2:
        return f"{number % 64:02x}"
    # Keep unchanged patch lists apart from frequently changing proofs and state.
    if name.endswith("-patches-list.json"):
        family, count = "patches", 64
    elif name.endswith("-extraction.json"):
        family, count = "extractions", 16
    elif name.endswith("-patches-bundle.json"):
        family, count = "bundles", 16
    elif name.startswith("internal/cache/release-pages/"):
        family, count = "releases", 32
    else:
        family, count = "state", 16
    return f"{family}/{number % count:02x}"


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def _catalog_state(cloud):
    active_fn = getattr(cloud, "active", None)
    sql_fn = getattr(cloud, "sql", None)
    if not callable(active_fn) or not callable(sql_fn):
        return None
    active = active_fn()
    if not active:
        return None
    tips = sql_fn(
        "SELECT seq,generation FROM catalog_generations"
        " WHERE status='ready' ORDER BY seq DESC LIMIT 1"
    )
    tip = tips[0] if tips else active
    # Rebuilds reuse sequence numbers, even for unrelated generations.
    return {
        "catalog_state": [active["seq"], tip["seq"]],
        "catalog_generations": [active["generation"], tip["generation"]],
    }


def document(cloud, root):
    try:
        body = cloud.get(MANIFEST_KEY)
    except Exception as error:
        if missing(error, MANIFEST_KEY):
            return None
        raise
    result = json.loads(body)
    if (result.get("format_version") not in (2, 3) or not isinstance(result.get("files"), dict)
            or not isinstance(result.get("blocks"), dict)):
        raise ValueError("Invalid checkpoint manifest")
    if "catalog_state" in result and (
        not isinstance(result["catalog_state"], list)
        or len(result["catalog_state"]) != 2
        or any(type(item) is not int or item < 1 for item in result["catalog_state"])
    ):
        raise ValueError("Invalid checkpoint catalog state")
    if "catalog_generations" in result and (
        "catalog_state" not in result
        or not isinstance(result["catalog_generations"], list)
        or len(result["catalog_generations"]) != 2
        or not all(isinstance(item, str) and item for item in result["catalog_generations"])
    ):
        raise ValueError("Invalid checkpoint generation identities")
    for name in result["files"]:
        target(root, name)
    for digest in list(result["files"].values()) + list(result["blocks"].values()):
        if not isinstance(digest, str) or not re.fullmatch("[a-f0-9]{64}", digest):
            raise ValueError("Invalid checkpoint digest")
    expected = {bucket(name, result["format_version"]) for name in result["files"]}
    if set(result["blocks"]) != expected:
        raise ValueError("Checkpoint block index mismatch")
    return result


def retained_keys(cloud, root):
    current = document(cloud, root)
    if current is None:
        return {LEGACY_KEY}
    return {MANIFEST_KEY} | {PREFIX + digest + ".json.gz" for digest in current["blocks"].values()}


def evict_key(cloud, key):
    if key.startswith(PREFIX) and key.endswith(".json.gz"):
        digest = key[len(PREFIX):-len(".json.gz")]
        if re.fullmatch("[a-f0-9]{64}", digest):
            cloud.transfers().path(digest).unlink(missing_ok=True)


def block_cache(cloud):
    transfers = cloud.transfers()
    # Same immutable byte cache, with a private remote namespace for checkpoint data.
    cache = BlobCache(
        transfers.directory,
        lambda key: gzip.decompress(cloud.get(PREFIX + key[8:] + ".json.gz")),
        lambda key, body: cloud.put(
            PREFIX + key[8:] + ".json.gz", gzip.compress(body, compresslevel=1, mtime=0)
        ),
        workers=transfers.workers,
    )
    cache.metrics, cache.guard, cache.locks = transfers.metrics, transfers.guard, transfers.locks
    return cache


def save(cloud, root, *, cleanup_obsolete=True):
    previous = document(cloud, root)
    known = set(previous["blocks"].values()) if previous else set()
    history_dir = root / "internal/cache/history"
    history_revision = history_index_revision(history_dir)
    paths = list((root / "internal/cache").rglob("*.json"))
    journal_path = history_dir / HISTORY_INDEX_UPDATE
    if journal_path in paths and journal_path.is_file() and not journal_path.is_symlink():
        # The journal contains both new indexes. Older primaries may be incomplete.
        superseded = {history_dir / name for name in HISTORY_INDEX_NAMES}
        paths = [path for path in paths if path not in superseded]
    paths += [root / "database/ids.json", root / "database/repository-metadata.json"]
    (root / "internal").mkdir(parents=True, exist_ok=True)
    # Stream into bounded blocks instead of keeping the full extraction history in RAM.
    with tempfile.TemporaryDirectory(
        prefix="checkpoint-blocks-", dir=root / "internal"
    ) as temporary:
        files, streams, hashes = {}, {}, {}

        def emit(group, data):
            streams[group].write(data)
            hashes[group].update(data)

        try:
            # Validate all files before uploading anything or replacing the pointer.
            for path in sorted(paths, key=lambda item: item.relative_to(root).as_posix()):
                if not path.is_file() or path.is_symlink():
                    continue
                name = path.relative_to(root).as_posix()
                target(root, name)
                try:
                    raw = path.read_bytes()
                except FileNotFoundError:
                    if name in HISTORY_DOCUMENTS:
                        raise
                    continue
                body = validate_payload(name, raw)
                files[name] = hashlib.sha256(body).hexdigest()
                group = bucket(name)
                if group not in streams:
                    block = Path(temporary) / group
                    block.parent.mkdir(parents=True, exist_ok=True)
                    streams[group] = block.open("wb")
                    hashes[group] = hashlib.sha256()
                    emit(group, b"{")
                else:
                    emit(group, b",")
                emit(group, encode(name) + b":" + encode(body.decode("utf-8")))
            for group in streams:
                emit(group, b"}")
        finally:
            for stream in streams.values():
                stream.close()
        # A captured journal carries both indexes, even during their first write.
        journal = f"internal/cache/history/{HISTORY_INDEX_UPDATE}"
        if journal not in files:
            missing_indexes = HISTORY_DOCUMENTS - {journal} - files.keys()
            previous_files = previous["files"] if previous else {}
            if missing_indexes and previous is None:
                # The first incremental save can retire the only legacy recovery archive.
                with legacy_archive(cloud) as archive:
                    if archive is not None:
                        previous_files = {
                            entry.name for entry in archive if entry.name in HISTORY_DOCUMENTS
                        }
            for relative in sorted(missing_indexes):
                if (relative in previous_files or journal in previous_files
                        or (root / relative).with_suffix(".json.gz").exists()):
                    raise ValueError(f"Missing checkpoint history index: {relative}")
        if history_index_revision(history_dir) != history_revision:
            raise RuntimeError("History indexes changed during checkpoint capture")
        blocks = {group: digest.hexdigest() for group, digest in hashes.items()}
        manifest = {"format_version": 3, "files": files, "blocks": blocks}
        state = _catalog_state(cloud)
        if state is not None:
            manifest.update(state)
        if manifest == previous:
            print("Checkpoint unchanged; no uploads", flush=True)
            if cleanup_obsolete:
                cleanup(cloud, previous)
            return
        cache = block_cache(cloud)
        # A reverted block may still exist after deferred cleanup. Require a fresh
        # byte comparison, just as for any other disposable cache hint.
        cache.probe_digests.update(getattr(cloud, "_deferred_checkpoint_digests", ()))
        before = cache.metrics["object_uploads"]

        def upload(item):
            group, digest = item
            if digest in known:
                cache.add("uploads_avoided")
                return
            body = (Path(temporary) / group).read_bytes()
            if hashlib.sha256(body).hexdigest() != digest:
                raise ValueError("Checkpoint block changed during upload")
            if cache._upload_hashed(body, known, digest) != digest:
                raise ValueError("Checkpoint upload digest mismatch")

        cache.parallel(upload, sorted(blocks.items()))
        uploaded = cache.metrics["object_uploads"] - before
        cloud.put(MANIFEST_KEY, encode(manifest))
        if cleanup_obsolete:
            cleanup(cloud, manifest)
        elif previous:
            # Defer R2 cleanup without growing the runner's local cache.
            cloud._deferred_checkpoint_digests = set(previous["blocks"].values()).difference(
                blocks.values()
            )
            for digest in cloud._deferred_checkpoint_digests:
                cache.path(digest).unlink(missing_ok=True)
        print(f"Checkpoint: {len(files)} files, {uploaded} changed blocks uploaded", flush=True)


def cleanup(cloud, current):
    """Only a committed complete manifest makes old private blocks disposable.

    All checkpoint writers/readers run under the catalog-refresh workflow lock.
    Listing also removes leftovers from interrupted uploads on the next success.
    """
    retained = {PREFIX + digest + ".json.gz" for digest in current["blocks"].values()}
    obsolete = []
    for page in cloud.s3.get_paginator("list_objects_v2").paginate(
        Bucket=cloud.bucket, Prefix="checkpoints/"
    ):
        for item in page.get("Contents", []):
            key = item["Key"]
            if (key.startswith(PREFIX) or key == LEGACY_KEY) and key not in retained:
                obsolete.append(key)

    def delete(keys):
        result = cloud.s3.delete_objects(
            Bucket=cloud.bucket,
            Delete={"Objects": [{"Key": key} for key in keys], "Quiet": True},
        )
        failed = {row["Key"] for row in result.get("Errors", [])}
        for key in set(keys) - failed:
            evict_key(cloud, key)
        if failed:
            raise RuntimeError("Checkpoint cleanup could not delete all obsolete blocks")

    cloud.transfers().parallel(
        delete, [obsolete[start:start + 1000] for start in range(0, len(obsolete), 1000)]
    )
    cloud._deferred_checkpoint_digests = set()


def payloads(cloud, root, current):
    cache = block_cache(cloud)
    items = sorted(current["blocks"].items())
    restored = {}
    for start in range(0, len(items), cache.workers):
        loaded = cache.parallel(
            lambda item: (item[0], json.loads(cache.read(item[1]))),
            items[start:start + cache.workers],
        )
        for group, entries in loaded:
            if not isinstance(entries, dict):
                raise ValueError("Invalid checkpoint block")
            for name, text in entries.items():
                target(root, name)
                if (name not in current["files"] or bucket(name, current["format_version"]) != group
                        or not isinstance(text, str)):
                    raise ValueError("Checkpoint block membership mismatch")
                body = text.encode("utf-8")
                if hashlib.sha256(body).hexdigest() != current["files"][name]:
                    raise ValueError("Checkpoint file integrity mismatch")
                restored[name] = validate_payload(name, body)
    if set(restored) != set(current["files"]):
        raise ValueError("Checkpoint file set mismatch")
    return restored


def restore(cloud, root, merge_ids, clean_inputs):
    current = document(cloud, root)
    # Unbound archives can bootstrap an empty database, but cannot override
    # a published catalog whose lineage cannot be established.
    state = _catalog_state(cloud) or {}
    if any((current or {}).get(key) != state.get(key)
           for key in ("catalog_state", "catalog_generations")):
        print("Skipping stale or unbound checkpoint for this catalog generation", flush=True)
        return
    restored = {}
    if current is None:
        with legacy_archive(cloud) as archive:
            if archive is None:
                return
            for member in archive:
                path = target(root, member.name)
                if not member.isfile() or path in restored:
                    raise ValueError("Unsafe checkpoint entry")
                payload = archive.extractfile(member).read()
                restored[path] = validate_payload(member.name, payload)
    else:
        restored = {
            target(root, name): body for name, body in payloads(cloud, root, current).items()
        }
    ids_path = (root / "database/ids.json").resolve()
    if ids_path in restored:
        published = json.loads(ids_path.read_bytes()) if ids_path.exists() else {}
        restored[ids_path] = encode(merge_ids(published, json.loads(restored[ids_path])))
    # Check every hash, path and ID conflict before the first local write.
    history_dir = (root / "internal/cache/history").resolve()
    archive_path = history_dir / "archive.json"
    manifest_path = root / "database/manifest.json"
    if (state and archive_path in restored and archive_path.is_file() and manifest_path.is_file()
            and json.loads(manifest_path.read_bytes()).get("generation")
            == state["catalog_generations"][0]):
        # A post-publish checkpoint may predate rollback reconciliation. Keep missing
        # identities from the downloaded generation, but prefer newer discovery edits.
        published = json.loads(archive_path.read_bytes())
        pending = json.loads(restored[archive_path])
        # Never carry a previous rollback's identity observations past activation.
        if pending.get("rollback", {}).get("generations") != state["catalog_generations"]:
            pending.pop("rollback", None)
            if "rollback" in published:
                pending["rollback"] = published["rollback"]
        # Publication can reassign IDs without changing the source observation.
        # The same scan's tombstones can be newer than its unchanged live rows.
        # For that scan the generation already has the authoritative identities.
        reconciled = {
            key for key, row in pending["sources"].items()
            if row.get("verified_at") and row == published["sources"].get(key)
        }
        pending["releases"] = {
            key: row for key, row in pending["releases"].items()
            if row["source_url"].lower() not in reconciled
        }
        updates = rediscovered_releases(published["releases"], pending["releases"])
        for key in updates:
            del pending["releases"][key]
        for row in updates.values():
            if row is None:
                continue
            if row["id"] in pending["releases"]:
                raise ValueError("Conflicting recovered release identities")
            pending["releases"][row["id"]] = row
        for section in ("sources", "releases"):
            pending[section] = {**published[section], **pending[section]}
        restored[archive_path] = encode(pending)
    history_documents = {
        name: restored.pop(history_dir / name)
        for name in (*HISTORY_INDEX_NAMES, HISTORY_INDEX_UPDATE) if history_dir / name in restored
    }
    if history_documents and history_documents.keys() < set(HISTORY_INDEX_NAMES):
        # Finish the local update while its original bundle files are still in place.
        finish_history_index_update(history_dir)
    for path, payload in restored.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as output:
                temporary = Path(output.name)
                output.write(payload)
            temporary.replace(path)
        finally:
            if temporary:
                temporary.unlink(missing_ok=True)
    if history_documents:
        restore_history_documents(history_dir, history_documents)
    if (root / "config/sources.json").exists():
        clean_inputs(root)
