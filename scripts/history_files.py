"""Atomic history writes and verified local recovery copies for the two history indexes."""

import gzip
import json
import os
import re
import tempfile
import zlib
from pathlib import Path

HISTORY_INDEX_UPDATE = "pending-indexes.json"
HISTORY_INDEX_NAMES = ("releases.json", "sources.json")


def history_index_revision(directory):
    """Detect revisions across an unlocked checkpoint scan."""
    revisions = []
    for name in (*HISTORY_INDEX_NAMES, HISTORY_INDEX_UPDATE):
        try:
            stat = (directory / name).stat()
        except FileNotFoundError:
            revisions.append(None)
        else:
            revisions.append((stat.st_ino, stat.st_mtime_ns, stat.st_size))
    return tuple(revisions)


def atomic_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as output:
            output.write(data)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _validate_index(value, path):
    if not isinstance(value, dict) or any(not isinstance(row, dict) for row in value.values()):
        raise ValueError(f"Invalid history index: {path}")
    if path.name == "sources.json":
        for key, row in value.items():
            cache_path = row.get("cache_path")
            parts = cache_path.split("/") if isinstance(cache_path, str) else []
            if (
                not isinstance(row.get("patches"), str) or not row["patches"].strip()
                or len(parts) != 5 or parts[:3] != ["internal", "cache", "history"]
                or "\\" in cache_path or not parts[3].endswith("-patch-bundles")
                or parts[4] != key + "-patches-bundle.json"
                or (
                    parts[3] != key.removesuffix("-stable") + "-patch-bundles"
                    and re.fullmatch(r"history-[a-f0-9]{24}-stable", key)
                )
            ):
                raise ValueError(f"Invalid history registry entry: {path}")
    elif any(
        not isinstance(flag, bool) for versions in value.values() for flag in versions.values()
    ):
        raise ValueError(f"Invalid release observations: {path}")
    return value


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate key in history index")
    return fields


def parse_history_document(data, path):
    value = json.loads(data, object_pairs_hook=_unique_fields)
    if path.name != HISTORY_INDEX_UPDATE:
        return _validate_index(value, path)
    if not isinstance(value, dict) or value.keys() != set(HISTORY_INDEX_NAMES):
        raise ValueError(f"Invalid history index update: {path}")
    for name in HISTORY_INDEX_NAMES:
        _validate_index(value[name], path.parent / name)
    return value


def snapshot_observations(snapshot):
    path = snapshot / "releases.json"
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return {}
    return parse_history_document(data, path)


def _encode_index(value):
    return (json.dumps(value, indent=2, sort_keys=True) + "\n").encode("utf-8")


def parse_history_bytes(data, path):
    """Return UTF-8 bytes and the validated index or pending update."""
    try:
        value = parse_history_document(data.decode("utf-8"), path)
    except (UnicodeDecodeError, json.JSONDecodeError):
        # Windows tools can write valid JSON with a BOM or in UTF-16/32.
        value = parse_history_document(data, path)
        return _encode_index(value), value
    return data, value


def _load_index(path):
    try:
        original = path.read_bytes()
        data, value = parse_history_bytes(original, path)
    except (ValueError, OSError, RecursionError) as primary_error:
        backup = path.with_suffix(".json.gz")
        try:
            # gzip verifies the stored CRC and length before returning the bytes.
            data, value = parse_history_bytes(gzip.decompress(backup.read_bytes()), path)
        except FileNotFoundError:
            if isinstance(primary_error, FileNotFoundError):
                return None, {}
            raise ValueError(f"Cannot recover {path} without a valid checkpoint") from primary_error
        except (OSError, EOFError, ValueError, RecursionError, zlib.error) as backup_error:
            raise ValueError(
                f"Cannot recover {path}: invalid or unreadable checkpoint"
            ) from backup_error
        original = None
    if data != original:
        atomic_write(path, data)
    return data, value


def _sync_backup(path, data):
    backup = path.with_suffix(".json.gz")
    try:
        if gzip.decompress(backup.read_bytes()) == data:
            return
    except (OSError, EOFError, zlib.error):
        pass
    atomic_write(backup, gzip.compress(data, compresslevel=1, mtime=0))


def read_index(path, *, repair_backup=False):
    if path.name in HISTORY_INDEX_NAMES:
        finish_history_index_update(path.parent)
    data, value = _load_index(path)
    if repair_backup and data is not None:
        _sync_backup(path, data)
    return value


def publish_index_bytes(path, data, current=None):
    """Publish validated index bytes and a matching local recovery copy."""
    if data == current:
        _sync_backup(path, data)
        return
    # An interruption after publishing the primary must leave a matching recovery copy.
    atomic_write(path.with_suffix(".json.gz"), gzip.compress(data, compresslevel=1, mtime=0))
    atomic_write(path, data)


def write_index(path, value):
    # Read before replacing so a damaged index cannot be silently reset.
    _validate_index(value, path)
    if path.name in HISTORY_INDEX_NAMES:
        finish_history_index_update(path.parent)
    current, previous = _load_index(path)
    data = current if current is not None and value == previous else _encode_index(value)
    publish_index_bytes(path, data, current)


def finish_history_index_update(directory):
    journal = directory / HISTORY_INDEX_UPDATE
    try:
        data = journal.read_bytes()
    except FileNotFoundError:
        return
    pending = parse_history_document(data, journal)
    for name in HISTORY_INDEX_NAMES:
        path = directory / name
        try:
            current = path.read_bytes()
        except FileNotFoundError:
            current = None
        # The validated journal supplies both complete indexes, even if old copies are damaged.
        publish_index_bytes(path, _encode_index(pending[name]), current)
    journal.unlink(missing_ok=True)


def restore_history_documents(directory, documents):
    """Restore validated checkpoint indexes after their bundle files are in place."""
    journal = directory / HISTORY_INDEX_UPDATE
    if HISTORY_INDEX_UPDATE in documents:
        atomic_write(journal, documents[HISTORY_INDEX_UPDATE])
        finish_history_index_update(directory)
        return

    complete = documents.keys() == set(HISTORY_INDEX_NAMES)
    if complete:
        # A reader can finish both indexes if restore stops after publishing the first.
        values = {
            name: parse_history_document(data, directory / name) for name, data in documents.items()
        }
        atomic_write(journal, _encode_index(values))
    for name, data in documents.items():
        publish_index_bytes(directory / name, data)
    if complete:
        journal.unlink(missing_ok=True)


def write_history_indexes(directory, registry, observations):
    """Make the inventory and registry recoverable as one completed discovery."""
    pending = {"releases.json": observations, "sources.json": registry}
    for name, value in pending.items():
        _validate_index(value, directory / name)
    # Both indexes refer to inputs that discovery has already written.
    atomic_write(directory / HISTORY_INDEX_UPDATE, _encode_index(pending))
    finish_history_index_update(directory)
